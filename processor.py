"""
Lyrics Video Processor
Handles: LRC parsing, ASS subtitle generation, video rendering, thumbnail creation
"""

from __future__ import annotations

import subprocess
import re
import os
import sys
import json
import math
import mimetypes
import textwrap
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageEnhance

import progress
import resources
from concurrency import render_timeout

if sys.platform == "win32":
    FONT_BOLD = "C:/Windows/Fonts/arialbd.ttf"
    FONT_REGULAR = "C:/Windows/Fonts/arial.ttf"
elif sys.platform == "darwin":
    FONT_BOLD = "/Library/Fonts/Arial Bold.ttf"
    FONT_REGULAR = "/Library/Fonts/Arial.ttf"
else:
    FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    FONT_REGULAR = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


# ─── Helpers ────────────────────────────────────────────────────────────────

def seconds_to_ass(t: float) -> str:
    """Convert float seconds → ASS timestamp  H:MM:SS.cc

    Rounding the whole value in centiseconds (instead of the fractional part)
    keeps the result valid: 5.995 s becomes 6.00 s, never the malformed 5.100.
    """
    total_cs = max(0, int(round(float(t) * 100)))
    h, rem = divmod(total_cs, 360_000)
    m, rem = divmod(rem, 6_000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


class RenderTimeout(RuntimeError):
    """An external render command ran past LYRIC_RENDER_TIMEOUT."""


def _run_render(cmd: list[str], what: str) -> None:
    """Run one FFmpeg command with a wall-clock limit.

    Without it a hung encode kept its job slot until the app was restarted.
    Raises RenderTimeout (a readable message) or CalledProcessError as before.
    """
    timeout = render_timeout()
    # Progress needs a known length, which only the full renders pass.
    duration = float(cmd[cmd.index("-t") + 1]) if "-t" in cmd else 0
    try:
        if progress.current() and duration > 0:
            result = progress.run_ffmpeg(cmd, duration, timeout)
        else:
            result = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RenderTimeout(
            f"{what} timed out after {int(timeout // 60)} minutes. "
            "The job was stopped; raise LYRIC_RENDER_TIMEOUT to allow longer renders."
        ) from exc
    if result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode, cmd, output=result.stdout, stderr=result.stderr
        )


def get_media_duration(path: str | Path) -> float:
    """Return duration of audio/video file in seconds."""
    result = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", str(path)],
        capture_output=True, text=True, check=True, encoding="utf-8", errors="replace",
        timeout=60,
    )
    data = json.loads(result.stdout)
    return float(data["format"]["duration"])


def _media_duration_or_none(path: str | Path) -> float | None:
    try:
        duration = get_media_duration(path)
    except Exception as exc:
        print(f"Could not read the duration of {path}: {exc}")
        return None
    return duration if duration > 0 else None


def _render_inputs(bg_path: str | Path, audio_path: str | Path) -> list[str]:
    """FFmpeg input arguments for a background plus one audio track."""
    return _get_ffmpeg_base(bg_path) + ["-i", str(bg_path), "-i", str(audio_path)]


def _output_limits(audio_path: str | Path, duration: float | None = None) -> list[str]:
    """Stream mapping and length for a looped background.

    The streams are named so a video background's own sound can never replace the
    song. The length is explicit because `-shortest` does not stop a
    `-stream_loop -1` video input in any reasonable time.
    """
    duration = duration or _media_duration_or_none(audio_path)
    length = ["-t", f"{duration:.3f}"] if duration else ["-shortest"]
    return ["-map", "0:v:0", "-map", "1:a:0", *length]


def concat_audio(files: list[Path], output: Path) -> Path:
    """Concatenate a list of audio files using ffmpeg concat filter to handle mixed formats."""
    if not files:
        return output
    if len(files) == 1:
        return files[0]
        
    cmd = ["ffmpeg", "-y"]
    filter_complex = ""
    for i, p in enumerate(files):
        cmd.extend(["-i", str(p)])
        filter_complex += f"[{i}:a]"
    filter_complex += f"concat=n={len(files)}:v=0:a=1[outa]"
    
    cmd.extend([
        "-filter_complex", filter_complex,
        "-map", "[outa]",
        "-c:a", "aac",
        "-b:a", "192k",
        str(output)
    ])
    _run_render(cmd, "Audio concatenation")
    return output


# ─── Lyrics Parsing ─────────────────────────────────────────────────────────

# Genius section header pattern: [Verse 1: Artist], [Chorus], [Hook], [Bridge], etc.
_GENIUS_SECTION_RE = re.compile(
    r"\["
    r"(?:Verse|Chorus|Hook|Bridge|Pre-Chorus|Outro|Intro|Interlude|Refrain|Skit|Spoken|Breakdown|Drop|Ad-?Libs?|Instrumental|Coda|Transition|Repeat|Tag|Part|Section)[^\]]*"
    r"\]",
    re.IGNORECASE,
)

# A whole line in square brackets is a section header in any language (Intro, Verso,
# Coro, Puente, Outro, ...). Sung lyrics never sit alone inside [].
_BRACKET_LINE_RE = re.compile(r"^\s*\[[^\]]*\]\s*$")

# Genius page title line, e.g. [Letra de "Dame Hombro"] or Lyrics for "Song".
_GENIUS_TITLE_RE = re.compile(r"^\s*\[?\s*(?:Letra de|Lyrics for|Lyrics)\b.*$", re.IGNORECASE)

# Genius uses (...) for annotations: crowd ad-libs, sound effects, stage directions,
# repeats like (x4), featured artist credits. None of them are sung lyrics.
_PAREN_ANNOTATION_RE = re.compile(r"\([^)]*\)")


def _clean_genius_line(line: str) -> str:
    """Strip Genius structural annotations ([Chorus], (Chay, chay)) from a lyric line."""
    line = _GENIUS_SECTION_RE.sub("", line)
    line = _PAREN_ANNOTATION_RE.sub("", line)
    return " ".join(line.split())


# LRC time tags: [mm:ss], [mm:ss.xx] or [mm:ss.xxx]. `[offset:±ms]` shifts
# every timestamp and is honoured by parse_lyrics.
_LRC_TIME_RE = re.compile(r"\[(\d+):(\d{1,2})(?:[.:](\d{1,6}))?\]")
_LRC_OFFSET_RE = re.compile(r"\[offset:\s*([+-]?\d+)\s*\]", re.IGNORECASE)


def _lrc_fraction_seconds(fraction: str | None) -> float:
    """LRC fractions are a decimal part of a second, whatever the digit count.

    ``[00:05.5]``, ``[00:05.50]`` and ``[00:05.500]`` all mean 5.5 s. Treating
    the digits as centiseconds made millisecond-precision files (common from
    some taggers) run late: ``.500`` was read as five whole seconds.
    """
    if not fraction:
        return 0.0
    return int(fraction) / (10 ** len(fraction))


# SRT / WebVTT cue timing: "00:00:05,000 --> 00:00:08,000" (hours optional).
_CUE_TIME = r"(?:(\d+):)?(\d{1,2}):(\d{1,2})[,.](\d{1,3})"
_CUE_RE = re.compile(rf"^\s*{_CUE_TIME}\s*-->\s*{_CUE_TIME}")
_CUE_MARKUP_RE = re.compile(r"<[^>]*>|\{\\[^}]*\}")


def _cue_seconds(hours, minutes, seconds, fraction) -> float:
    return (int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
            + _lrc_fraction_seconds(fraction))


def _parse_cues(text: str) -> list[tuple[float, float, str]]:
    """SRT/VTT cues as (start, end, text); empty when the file has none."""
    lines = text.splitlines()
    cue_lines = [i for i, line in enumerate(lines) if _CUE_RE.match(line)]
    cues = []
    for position, index in enumerate(cue_lines):
        match = _CUE_RE.match(lines[index])
        stop = cue_lines[position + 1] if position + 1 < len(cue_lines) else len(lines)
        body = []
        for line in lines[index + 1:stop]:
            if not line.strip():
                break
            body.append(line)
        cleaned = _clean_genius_line(_CUE_MARKUP_RE.sub("", " ".join(body)))
        if cleaned:
            start = _cue_seconds(*match.groups()[:4])
            end = _cue_seconds(*match.groups()[4:])
            cues.append((round(start, 3), round(max(start, end), 3), cleaned))
    return sorted(cues, key=lambda item: item[0])


def parse_timed_lyrics(
    lyrics_path: str | Path,
) -> list[tuple[float | None, float | None, str]]:
    """
    Parse lyrics file into (start, end, text).
    Supports:
      • LRC format  [mm:ss.xx] text — any fraction length, several timestamps
        per line, and a [offset:±ms] session offset. A time tag with no text
        ends the line before it (an instrumental break).
      • SRT / WebVTT cues, with their own end times
      • Plain text  (no timestamps, auto-timed later)
    start is None for untimed text; end is None when the file does not say.
    """
    text = Path(lyrics_path).read_text(encoding="utf-8-sig", errors="replace")

    cues = _parse_cues(text)
    if cues:
        return cues

    offset = 0.0
    offset_match = _LRC_OFFSET_RE.search(text)
    if offset_match:
        try:
            offset = int(offset_match.group(1)) / 1000.0
        except ValueError:
            offset = 0.0

    # LRC. A line may carry more than one timestamp ("[00:10][00:42]chorus"),
    # and lines without a time tag (metadata such as [ar:...]) are ignored.
    timed_lines: list[tuple[float, str]] = []
    breaks: list[float] = []
    for raw in text.splitlines():
        tags = list(_LRC_TIME_RE.finditer(raw))
        if not tags:
            continue
        body = raw[tags[-1].end():].strip()
        cleaned = _clean_genius_line(body)
        for tag in tags:
            mm, ss, fraction = tag.group(1), tag.group(2), tag.group(3)
            ts = int(mm) * 60 + int(ss) + _lrc_fraction_seconds(fraction) + offset
            ts = max(0.0, round(ts, 3))
            if cleaned:
                timed_lines.append((ts, cleaned))
            else:
                breaks.append(ts)

    if timed_lines:
        breaks.sort()
        timed_lines.sort(key=lambda item: item[0])
        result = []
        for index, (start, line) in enumerate(timed_lines):
            following = timed_lines[index + 1][0] if index + 1 < len(timed_lines) else None
            end = next(
                (b for b in breaks if b > start and (following is None or b < following)),
                None,
            )
            result.append((start, end, line))
        return result

    # Plain text – strip blank lines and section headers like [Chorus], [Verse 1], etc.
    lines = []
    for l in text.splitlines():
        s = l.strip()
        if not s:
            continue
        if _BRACKET_LINE_RE.match(s) or _GENIUS_TITLE_RE.match(s):
            continue
        cleaned = _clean_genius_line(s)
        if cleaned:
            lines.append(cleaned)
    return [(None, None, line) for line in lines]


def parse_lyrics(lyrics_path: str | Path) -> list[tuple[float | None, str]]:
    """(timestamp_or_None, text) pairs; see parse_timed_lyrics."""
    return [(start, text) for start, _end, text in parse_timed_lyrics(lyrics_path)]


def _anchor_to_vocal_onset(
    timed: list[dict],
    vocal_onset: float,
    tolerance: float = 1.0,
    max_shift: float = 3.0,
) -> list[dict]:
    """
    If the aligner starts the first lyric well after the vocals really begin, the
    whole timeline is late by that same amount. Shift every line and word by it so
    the lyrics stay in sync with the audio.

    The shift is capped at `max_shift` seconds: the onset detector works on the
    stem's own loudness, so a breath or backing vocal early in the track can make
    it report an onset far before the singing, and pulling the whole timeline back
    by that much would break a song that was already aligned.
    """
    if not timed:
        return timed
    delta = float(vocal_onset) - float(timed[0]["start"])
    if delta >= -tolerance:
        # Only pull the timeline earlier when the aligner started it late by more than tolerance.
        return timed
    if -delta > max_shift:
        print(
            f"Vocal onset {float(vocal_onset):.2f}s is {-delta:.2f}s before the first "
            f"lyric line; too far to trust (max {max_shift:.1f}s), keeping alignment as is."
        )
        return timed
    shifted = []
    for item in timed:
        new = dict(item)
        new["start"] = max(0.0, float(item["start"]) + delta)
        new["end"] = max(new["start"] + 0.1, float(item["end"]) + delta)
        if item.get("words"):
            new["words"] = [
                {**w, "start": max(0.0, w["start"] + delta), "end": max(0.0, w["end"] + delta)}
                for w in item["words"]
            ]
        shifted.append(new)
    return shifted


def alignment_engine(json_path: str | Path) -> str:
    """Which engine wrote an alignment file ("" when it does not say)."""
    try:
        with open(json_path, "r", encoding="utf-8") as fh:
            return str(json.load(fh).get("engine", ""))
    except Exception:
        return ""


def correct_late_start(timed: list[dict], audio_path: str | Path, engine: str) -> list[dict]:
    """Onset anchoring for transcribe-then-match results.

    The forced aligner places every word on the audio itself, so the correction
    is only for engines that can start the first line too late.
    """
    if engine in ("mms_forced_align", "forced_whisper_combo"):
        return timed
    try:
        from aligners.audio_utils import detect_first_vocal_onset

        vocal_onset = detect_first_vocal_onset(str(audio_path))
        if vocal_onset is not None:
            print(f"First vocal onset on the vocal stem: {vocal_onset:.2f}s")
            return _anchor_to_vocal_onset(timed, vocal_onset)
    except Exception as onset_err:
        print(f"Vocal onset anchoring skipped: {onset_err}")
    return timed


def assign_timestamps(
    lyrics: list[tuple],
    total_duration: float,
    start_offset: float = 2.0,
) -> list[dict]:
    """
    Returns list of dicts with start, end, text, words.
    Accepts (start, text) or (start, end, text) items. Existing timestamps are
    used directly; otherwise the duration is split evenly with a brief lead-in.
    A line with its own end time is marked "explicit_end".
    """
    rows = [(item[0], item[1] if len(item) == 3 else None, item[-1]) for item in lyrics]
    if rows and rows[0][0] is None:
        available = total_duration - start_offset
        interval = available / max(len(rows), 1)
        rows = [(start_offset + i * interval, None, txt) for i, (_, _, txt) in enumerate(rows)]

    result = []
    for i, (start, explicit_end, txt) in enumerate(rows):
        following = rows[i + 1][0] if i + 1 < len(rows) else total_duration
        if explicit_end is not None and explicit_end > start:
            # Overlapping cues would draw two lines on top of each other.
            end = min(explicit_end, following) if following > start else explicit_end
            result.append({"start": start, "end": end, "text": txt, "words": [],
                           "explicit_end": True})
        else:
            result.append({"start": start, "end": max(following, start + 0.1),
                           "text": txt, "words": []})
    return result


# ─── Lyric styles ─────────────────────────────────────────
# Style presets, their fine-tune options and ASS generation live in
# lyric_styles.py so the renderer and /api/style_specs read one spec. They are
# re-exported here because tests, tools and app.py import them from processor.
from lyric_styles import (  # noqa: E402,F401
    STYLE_SPECS,
    _clean_word_timings,
    _karaoke_units,
    _lyric_font_path,
    generate_ass,
    parse_style_options,
    sanitize_style_options,
    style_specs_payload,
)


# ─── Thumbnail Generation ────────────────────────────────────────────────────

def is_video_file(path: str | Path) -> bool:
    mime, _ = mimetypes.guess_type(str(path))
    return bool(mime and mime.startswith("video/"))


def extract_video_frame(video_path: str | Path, frame_path: str | Path) -> Path:
    """Save the first frame of a video as an image."""
    _run_render(
        ["ffmpeg", "-y", "-i", str(video_path), "-frames:v", "1", "-q:v", "2", str(frame_path)],
        "Background frame extraction",
    )
    return Path(frame_path)


def generate_thumbnail(
    bg_path: str | Path,
    output_path: str | Path,
    title: str = "",
    artist: str = "",
    size: tuple[int, int] = (1280, 720),
    font_name: str = "NEDO",
) -> None:
    """Create a YouTube thumbnail at 1280×720."""
    # Decode to a bounded size: a 40-megapixel upload only needs a 1280x720
    # thumbnail, and the context manager releases the handle (Windows otherwise
    # keeps the upload folder locked, so cleanup silently fails).
    frame_path = None
    if is_video_file(bg_path):
        frame_path = Path(output_path).with_name("_bg_frame.jpg")
        bg_path = extract_video_frame(bg_path, frame_path)
    with Image.open(bg_path) as source:
        source.draft("RGB", (3840, 2160))
        img = source.convert("RGB")
    if frame_path:
        frame_path.unlink(missing_ok=True)

    # Smart crop to 16:9
    w, h = img.size
    target_ratio = size[0] / size[1]
    current_ratio = w / h
    if current_ratio > target_ratio:
        new_w = int(h * target_ratio)
        left = (w - new_w) // 2
        img = img.crop((left, 0, left + new_w, h))
    else:
        new_h = int(w / target_ratio)
        top = (h - new_h) // 2
        img = img.crop((0, top, w, top + new_h))

    img = img.resize(size, Image.LANCZOS)

    draw = ImageDraw.Draw(img)

    def load_font(path, size):
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            return ImageFont.load_default()

    # Same resolution as the lyric renderer, so bundled fonts show up here too.
    font_path_bold = _lyric_font_path(font_name, bold=True) or FONT_BOLD
    font_path_reg = _lyric_font_path(font_name, bold=False) or FONT_REGULAR

    cx = size[0] // 2
    font_size_title = 0

    # Title (large, bold, centered)
    if title:
        max_width = size[0] - 60
        font_size_title = 280
        font_title = load_font(font_path_bold, font_size_title)
        
        while font_size_title > 40:
            bbox = draw.textbbox((0, 0), title, font=font_title)
            if (bbox[2] - bbox[0]) <= max_width:
                break
            font_size_title -= 10
            font_title = load_font(font_path_bold, font_size_title)

        ty = size[1] // 2 - (60 if artist else 0)
        
        # Drop shadow
        draw.text((cx + 12, ty + 12), title, font=font_title, fill=(0, 0, 0, 200), anchor="mm")
        # Main text with outline
        draw.text((cx, ty), title, font=font_title, fill=(255, 255, 255, 255), anchor="mm", stroke_width=6, stroke_fill=(0, 0, 0, 255))

    # Artist name (smaller, below title or centered if no title)
    if artist:
        max_width = size[0] - 80
        font_size_artist = 120
        font_artist = load_font(font_path_reg, font_size_artist)
        
        while font_size_artist > 30:
            bbox = draw.textbbox((0, 0), artist, font=font_artist)
            if (bbox[2] - bbox[0]) <= max_width:
                break
            font_size_artist -= 5
            font_artist = load_font(font_path_reg, font_size_artist)

        if title:
            ay = size[1] // 2 + (font_size_title // 2) + 10
        else:
            ay = size[1] // 2
        
        # Drop shadow
        draw.text((cx + 6, ay + 6), artist, font=font_artist, fill=(0, 0, 0, 200), anchor="mm")
        # Main text with outline
        draw.text((cx, ay), artist, font=font_artist, fill=(255, 255, 255, 255), anchor="mm", stroke_width=4, stroke_fill=(0, 0, 0, 255))

    img = img.convert("RGB")
    img.save(str(output_path), "JPEG", quality=95, optimize=True)


# ─── Video Generation ────────────────────────────────────────────────────────

_VIDEO_SCALE = "scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,setsar=1"

_FFMPEG_BASE_IMAGE = [
    "ffmpeg", "-y",
    "-loop", "1",          # still image → loop
]

_FFMPEG_BASE_VIDEO = [
    "ffmpeg", "-y",
    "-stream_loop", "-1",  # video → loop
]

def _get_ffmpeg_base(bg_path: str | Path) -> list[str]:
    if is_video_file(bg_path):
        return _FFMPEG_BASE_VIDEO
    return _FFMPEG_BASE_IMAGE

_VIDEO_ENCODE = [
    "-c:v", "libx264",
    "-preset", "ultrafast",
    "-tune", "stillimage",
    "-crf", "23",
    "-c:a", "aac",
    "-b:a", "192k",
    "-pix_fmt", "yuv420p",
    "-movflags", "+faststart",
]


def _video_encode_args() -> list[str]:
    """Encode flags plus the per-encode thread cap."""
    return [*_VIDEO_ENCODE, "-threads", str(resources.render_threads())]


@contextmanager
def _sized_background(bg_path: str | Path, output_path: str | Path):
    """An image background resized to 1080p once, for the length of one render.

    `-loop 1` decodes and scales the source again for every frame, so a large
    photo held a render to a few frames per second.
    """
    if is_video_file(bg_path):
        yield bg_path
        return
    output = Path(output_path)
    sized = output.with_name(f"_{output.stem}_bg.jpg")
    try:
        _run_render(
            ["ffmpeg", "-y", "-i", str(bg_path), "-vf", _VIDEO_SCALE,
             "-frames:v", "1", "-q:v", "2", str(sized)],
            "Background resize",
        )
        yield sized
    finally:
        sized.unlink(missing_ok=True)


def _build_audio(work_dir: Path, main_audio: Path, outro_audio: Path | None) -> Path:
    if outro_audio:
        combined = work_dir / "_combined.m4a"
        return concat_audio([main_audio, outro_audio], combined)
    return main_audio


def generate_instrumental_video(
    bg_path: str | Path,
    audio_path: str | Path,
    output_path: str | Path,
    outro_path: str | Path | None = None,
    title: str = "",
    artist: str = "",
    font_name: str = "NEDO",
) -> None:
    """Background image + audio (no lyrics overlay)."""
    work_dir = Path(output_path).parent
    audio = _build_audio(work_dir, Path(audio_path), Path(outro_path) if outro_path else None)

    # Optional title watermark using drawtext with textfile= to avoid special-char escaping issues
    vf = _VIDEO_SCALE
    textfile_path = None
    if title or artist:
        label = f"{artist} \u2014 {title}" if (artist and title) else (title or artist)
        textfile_path = work_dir / "_watermark.txt"
        textfile_path.write_text(label, encoding="utf-8")
        textfile_escaped = _ffmpeg_escape_path(str(textfile_path))
        # Same font as the lyrics video, so the watermark matches the style.
        fontfile = _lyric_font_path(font_name, bold=False) or FONT_REGULAR
        fontfile_escaped = _ffmpeg_escape_path(fontfile)
        vf += (
            f",drawtext=fontfile={fontfile_escaped}:textfile={textfile_escaped}"
            f":fontsize=36:fontcolor=white@0.7:bordercolor=black@0.5:borderw=2"
            f":x=40:y=40"
        )

    with _sized_background(bg_path, output_path) as background:
        cmd = [
            *_render_inputs(background, audio),
            "-vf", vf,
            *_output_limits(audio),
            *_video_encode_args(),
            str(output_path),
        ]
        _run_render(cmd, "Instrumental video render")


def write_timing_files(timed: list[dict], work_dir: Path) -> tuple[Path, Path]:
    """Write lyrics.srt and lyrics.lrc from these timings.

    Shared by the first render and the editor re-render, so a corrected video
    never ships beside the original, out-of-date subtitles.
    """
    def split_time(value: float, per_second: int) -> tuple[int, int, int]:
        """(minutes, seconds, fraction), rounded once so 2.3 s is not 2.299."""
        total = max(0, int(round(float(value) * per_second)))
        seconds, fraction = divmod(total, per_second)
        minutes, seconds = divmod(seconds, 60)
        return minutes, seconds, fraction

    def srt_time(value: float) -> str:
        minutes, seconds, ms = split_time(value, 1000)
        hours, minutes = divmod(minutes, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}"

    texts = [" ".join(str(item["text"]).split()) for item in timed]
    srt_lines = [
        f"{i + 1}\n{srt_time(item['start'])} --> {srt_time(item['end'])}\n{text}\n"
        for i, (item, text) in enumerate(zip(timed, texts))
    ]
    srt_path = work_dir / "lyrics.srt"
    srt_path.write_text("\n".join(srt_lines), encoding="utf-8")

    lrc_lines = []
    for item, text in zip(timed, texts):
        minutes, seconds, cs = split_time(item["start"], 100)
        lrc_lines.append(f"[{minutes:02d}:{seconds:02d}.{cs:02d}]{text}")
    lrc_path = work_dir / "lyrics.lrc"
    lrc_path.write_text("\n".join(lrc_lines), encoding="utf-8")
    return srt_path, lrc_path


def generate_lyrics_video(
    bg_path: str | Path,
    audio_path: str | Path,
    vocals_path: str | Path,
    lyrics_path: str | Path,
    output_path: str | Path,
    outro_path: str | Path | None = None,
    title: str = "",
    artist: str = "",
    font_name: str = "NEDO",
    font_size: int = 90,
    word_highlight: bool = True,
    language: str = "en",
    active_color: str = "#FFFFFF",
    upcoming_color: str = "#FF0000",
    sung_color: str = "#FFFFFF",
    lyric_style: str = "classic",
    outro_text: str = "Thanks for watching!",
    style_options: dict | None = None,
    warnings: list | None = None,
    alignment_json: str | None = None,
) -> None:
    """Background image + synced lyrics subtitles + audio.

    `alignment_json` is timing already computed for these lyrics (by the Colab
    worker); without it, untimed lyrics are aligned here.
    """
    work_dir = Path(output_path).parent
    audio = _build_audio(work_dir, Path(audio_path), Path(outro_path) if outro_path else None)
    duration = get_media_duration(audio)
    # Lyrics belong to the song itself; the outro only gets its own line.
    main_dur = get_media_duration(audio_path) if outro_path else duration

    timed_parsed = parse_timed_lyrics(lyrics_path)
    parsed = [(start, text) for start, _end, text in timed_parsed]

    needs_alignment = parsed and parsed[0][0] is None
    if needs_alignment:
        print("Un-timed lyrics detected. Running intelligent alignment on vocals...")
        try:
            from aligners import align, parse_alignment_json
            # Align a pre-cleaned lyrics file: the aligner must never time section
            # headers like [Chorus] or annotations like (Chay, chay), or the real
            # lyrics start late.
            cleaned_lyrics_path = work_dir / "_cleaned_lyrics.txt"
            cleaned_lyrics_path.write_text(
                "\n".join(txt for _, txt in parsed),
                encoding="utf-8",
            )
            # Keep the timing JSON inside this job's own output folder: the
            # default name is derived from the audio basename, so two jobs with
            # the same song title would otherwise share (and overwrite) it.
            align_json = alignment_json or align(
                str(vocals_path),
                str(cleaned_lyrics_path),
                output_json=str(work_dir / "_alignment.json"),
                language=language or None,
            )
            timed_raw = parse_alignment_json(align_json)
            timed = []
            for seg in timed_raw:
                clean_text = _clean_genius_line(seg.get("text", ""))
                if clean_text:
                    seg = dict(seg)
                    seg["text"] = clean_text
                    timed.append(seg)
            timed = timed or timed_raw
            engine = alignment_engine(align_json)
            if engine == "heuristic" and warnings is not None:
                warnings.append(
                    "No alignment model could run, so the lyric timing is only an estimate. "
                    "Check it in the Lyric Editor."
                )
            timed = correct_late_start(timed, vocals_path, engine)
        except Exception as e:
            print(f"Alignment engine failed: {e}. Falling back to even spacing.")
            if warnings is not None:
                warnings.append(
                    f"Lyric alignment failed, so lines are evenly spaced, not synced ({e})."
                )
            timed = assign_timestamps(parsed, main_dur)
    else:
        timed = assign_timestamps(timed_parsed, main_dur)

    # Prevent the last lyric from staying on screen forever during an outro
    if timed:
        last_item = timed[-1]
        if "words" in last_item and last_item["words"]:
            # If we have word-level timestamps, cap the line end to shortly after the last word
            last_word_end = last_item["words"][-1]["end"]
            new_end = last_word_end + 1.0
            if new_end < last_item["end"]:
                last_item["end"] = new_end
        elif not last_item.get("explicit_end") and last_item["end"] - last_item["start"] > 8.0:
            # If no word-level timestamps, just cap at 8 seconds max
            last_item["end"] = last_item["start"] + 8.0

    if outro_path:
        outro_dur = get_media_duration(outro_path)
        for item in timed:
            if item["start"] < main_dur < item["end"]:
                item["end"] = main_dur
        timed.append({
            "start": main_dur,
            "end": main_dur + outro_dur,
            "text": outro_text or "Thanks for watching!",
            "words": [],
            "outro": True,
        })

    # Repair implausible word spacing before SRT/LRC/ASS are written, so the
    # video and the downloadable timing files agree.
    timed = [_clean_word_timings(item) for item in timed]

    write_timing_files(timed, work_dir)

    # Write ASS file
    ass_content = generate_ass(
        timed, title=title, artist=artist, total_duration=duration,
        font_name=font_name, font_size=font_size, word_highlight=word_highlight,
        active_color=active_color, upcoming_color=upcoming_color, sung_color=sung_color,
        lyric_style=lyric_style, style_options=style_options,
    )
    ass_path = work_dir / "_lyrics.ass"
    ass_path.write_text(ass_content, encoding="utf-8")

    ass_path_escaped = _ass_escape_path(str(ass_path))
    base_dir_escaped = _ass_escape_path(str(Path(__file__).parent.resolve()))
    vf = f"{_VIDEO_SCALE},subtitles={ass_path_escaped}:fontsdir={base_dir_escaped}"

    with _sized_background(bg_path, output_path) as background:
        cmd = [
            *_render_inputs(background, audio),
            "-vf", vf,
            *_output_limits(audio, duration),
            *_video_encode_args(),
            str(output_path),
        ]
        _run_render(cmd, "Lyrics video render")

    # Returned so the editor can keep word-level timings instead of re-reading
    # the line-level SRT.
    return timed


# ─── Style preview renders ──────────────────────────────────────────

_PREVIEW_SECONDS = 5.8
_PREVIEW_LINES = (
    (0.5, 2.5, "this is how your lyrics will look"),
    (2.8, 5.2, "every style has its own motion"),
)


def preview_segments() -> list[dict]:
    """Fixed sample lines with word timings, so every preview is comparable."""
    segments = []
    for start, end, text in _PREVIEW_LINES:
        words = text.split()
        step = (end - start) / len(words)
        segments.append({
            "start": start,
            "end": end,
            "text": text,
            "words": [
                {"text": word,
                 "start": round(start + index * step, 3),
                 "end": round(start + (index + 1) * step, 3)}
                for index, word in enumerate(words)
            ],
        })
    return segments


def render_style_preview(
    bg_path: str | Path,
    out_path: str | Path,
    lyric_style: str = "classic",
    font_name: str = "NEDO",
    font_size: int = 90,
    active_color: str = "#FFFFFF",
    upcoming_color: str = "#FF0000",
    sung_color: str = "#FFFFFF",
    word_highlight: bool = True,
    style_options: dict | None = None,
) -> Path:
    """Render the fixed sample line in one style, at 720p, for the picker.

    Fast by construction: no audio, 24 fps, 5.8 s, ultrafast x264. The clip is
    cached by the caller, so switching styles usually costs one file read.
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ass_content = generate_ass(
        preview_segments(),
        total_duration=_PREVIEW_SECONDS,
        font_name=font_name,
        font_size=font_size,
        word_highlight=word_highlight,
        active_color=active_color,
        upcoming_color=upcoming_color,
        sung_color=sung_color,
        lyric_style=lyric_style,
        style_options=style_options,
    )
    ass_path = out_path.with_suffix(".ass")
    ass_path.write_text(ass_content, encoding="utf-8")
    fonts_dir = _ass_escape_path(str(Path(__file__).parent.resolve()))
    vf = (
        f"{_VIDEO_SCALE},scale=1280:720,setsar=1,"
        f"subtitles={_ass_escape_path(str(ass_path))}:fontsdir={fonts_dir}"
    )
    try:
        with _sized_background(bg_path, out_path) as background:
            cmd = _get_ffmpeg_base(background) + [
                "-i", str(background),
                "-vf", vf,
                "-t", f"{_PREVIEW_SECONDS:.1f}",
                "-r", "24",
                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
                "-crf", "28", "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-an",
                str(out_path),
            ]
            _run_render(cmd, "Style preview render")
    except Exception:
        # Never leave a half-written clip behind: the caller publishes only
        # complete files, and a truncated MP4 must not survive for reuse.
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        try:
            ass_path.unlink()
        except OSError:
            pass
    return out_path


def _ffmpeg_escape(text: str) -> str:
    """Escape text for use inside ffmpeg drawtext text= value."""
    return text.replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")


def _ffmpeg_escape_path(path: str) -> str:
    """Escape a file path for use in an ffmpeg filter option value (e.g. drawtext fontfile/textfile).
    Converts backslashes to forward slashes, escapes colons (Windows drive letters),
    and wraps the whole path in single quotes to handle spaces in directory names."""
    p = path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    return f"'{p}'"


def _ass_escape_path(path: str) -> str:
    # FFmpeg subtitles filter path escaping (Windows drive letters, colons)
    # The entire path must be wrapped in single quotes to handle spaces correctly.
    p = path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    return f"'{p}'"


# ─── Editor Re-render Support ────────────────────────────────────────────────

def _retime_segment_words(segment: dict) -> dict:
    """Rescale a segment's word timings onto its edited [start, end].

    The editor changes a line's start/end but not every word, so the words are
    mapped from the segment's original span onto its current one. A line whose
    text was edited keeps its words too; generate_ass ignores them once they no
    longer spell the line.
    """
    words = segment.get("words") or []
    if not words:
        return segment
    try:
        start = float(segment.get("start", 0.0))
        end = float(segment.get("end", start))
        orig_start = float(segment.get("orig_start", start))
        orig_end = float(segment.get("orig_end", end))
    except (TypeError, ValueError):
        return segment

    old_span = orig_end - orig_start
    new_span = end - start
    if old_span <= 0 or new_span <= 0:
        return segment
    if abs(old_span - new_span) < 1e-6 and abs(orig_start - start) < 1e-6:
        return segment

    scale = new_span / old_span
    retimed = []
    for word in words:
        try:
            word_start = float(word["start"])
            word_end = float(word["end"])
        except (KeyError, TypeError, ValueError):
            retimed.append(word)
            continue
        new_start = start + (word_start - orig_start) * scale
        new_end = start + (word_end - orig_start) * scale
        new_start = min(max(new_start, start), max(start, end - 0.02))
        new_end = min(max(new_end, new_start + 0.02), end)
        retimed.append({**word, "start": round(new_start, 3), "end": round(new_end, 3)})

    updated = dict(segment)
    updated["words"] = retimed
    return updated


def rerender_lyrics_video(
    bg_path,
    audio_path,
    segments: list,
    output_path,
    font_name: str = "NEDO",
    font_size: int = 90,
    active_color: str = "#FFFFFF",
    upcoming_color: str = "#FF0000",
    sung_color: str = "#FFFFFF",
    lyric_style: str = "classic",
    word_highlight: bool = True,
    style_options: dict | None = None,
) -> None:
    """
    Re-render a lyrics video from Lyric Editor-corrected segments.

    Uses the same style presets and karaoke word timings as the original
    render, plus the per-segment x/y offsets stored by the editor.
    """
    work_dir = Path(output_path).parent
    work_dir.mkdir(parents=True, exist_ok=True)

    duration = _media_duration_or_none(audio_path)
    prepared = [_clean_word_timings(_retime_segment_words(segment)) for segment in segments]
    # Rewrite the timestamp files too: download-all used to pair a corrected
    # video with the original, uncorrected SRT/LRC.
    write_timing_files(prepared, work_dir)
    ass_content = generate_ass(
        prepared,
        # Letterbox, bar and scanlines must last as long as the video does.
        total_duration=duration or 0,
        font_name=font_name,
        font_size=font_size,
        word_highlight=word_highlight,
        active_color=active_color,
        upcoming_color=upcoming_color,
        sung_color=sung_color,
        lyric_style=lyric_style,
        style_options=style_options,
    )
    # Named after the video: a re-render and a restyle may run at the same time.
    ass_path = work_dir / f"_{Path(output_path).stem}.ass"
    ass_path.write_text(ass_content, encoding="utf-8")

    ass_escaped = _ass_escape_path(str(ass_path))
    base_dir_escaped = _ass_escape_path(str(Path(__file__).parent.resolve()))
    vf = f"{_VIDEO_SCALE},subtitles={ass_escaped}:fontsdir={base_dir_escaped}"

    with _sized_background(bg_path, output_path) as background:
        cmd = [
            *_render_inputs(background, audio_path),
            "-vf", vf,
            *_output_limits(audio_path, duration),
            *_video_encode_args(),
            str(output_path),
        ]
        _run_render(cmd, "Corrected lyrics video render")
