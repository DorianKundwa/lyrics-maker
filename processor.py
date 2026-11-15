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
from functools import lru_cache
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageEnhance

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
    try:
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


def parse_lyrics(lyrics_path: str | Path) -> list[tuple[float | None, str]]:
    """
    Parse lyrics file.
    Supports:
      • LRC format  [mm:ss.xx] text — any fraction length, several timestamps
        per line, and a [offset:±ms] session offset
      • SRT-style   timestamp --> timestamp\\ntext
      • Plain text  (no timestamps, auto-timed later)
    Returns list of (timestamp_or_None, text).
    """
    text = Path(lyrics_path).read_text(encoding="utf-8", errors="replace")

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
    for raw in text.splitlines():
        tags = list(_LRC_TIME_RE.finditer(raw))
        if not tags:
            continue
        body = raw[tags[-1].end():].strip()
        cleaned = _clean_genius_line(body)
        if not cleaned:
            continue
        for tag in tags:
            mm, ss, fraction = tag.group(1), tag.group(2), tag.group(3)
            ts = int(mm) * 60 + int(ss) + _lrc_fraction_seconds(fraction) + offset
            timed_lines.append((max(0.0, round(ts, 3)), cleaned))

    if timed_lines:
        return sorted(timed_lines, key=lambda item: item[0])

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
    return [(None, line) for line in lines]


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


def assign_timestamps(
    lyrics: list[tuple[float | None, str]],
    total_duration: float,
    start_offset: float = 2.0,
) -> list[dict]:
    """
    Returns list of dicts with start, end, text, words.
    If timestamps already exist they are used directly.
    Otherwise the duration is split evenly with a brief lead-in.
    """
    if lyrics and lyrics[0][0] is not None:
        # already timed
        timed = [(t, txt) for t, txt in lyrics]
    else:
        n = len(lyrics)
        available = total_duration - start_offset
        interval = available / max(n, 1)
        timed = [(start_offset + i * interval, txt) for i, (_, txt) in enumerate(lyrics)]

    result = []
    for i, (start, txt) in enumerate(timed):
        end = timed[i + 1][0] if i + 1 < len(timed) else total_duration
        result.append({"start": start, "end": end, "text": txt, "words": []})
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

def generate_thumbnail(
    bg_path: str | Path,
    output_path: str | Path,
    title: str = "",
    artist: str = "",
    size: tuple[int, int] = (1280, 720),
    font_name: str = "Arial",
) -> None:
    """Create a YouTube thumbnail at 1280×720."""
    # Decode to a bounded size: a 40-megapixel upload only needs a 1280x720
    # thumbnail, and the context manager releases the handle (Windows otherwise
    # keeps the upload folder locked, so cleanup silently fails).
    with Image.open(bg_path) as source:
        source.draft("RGB", (3840, 2160))
        img = source.convert("RGB")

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
    mime, _ = mimetypes.guess_type(str(bg_path))
    if mime and mime.startswith('video/'):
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


def _render_threads() -> int:
    """Threads per FFmpeg encode, budgeted across the concurrently running songs.

    Three jobs encoding 1080p with the default thread count fight over the same
    cores and end up slower than one at a time, so the budget is divided.
    """
    try:
        jobs = max(1, int(os.environ.get("LYRIC_JOB_CONCURRENCY", "3")))
    except ValueError:
        jobs = 3
    return max(1, (os.cpu_count() or 4) // jobs)


def _video_encode_args() -> list[str]:
    """Encode flags plus the per-encode thread cap."""
    return [*_VIDEO_ENCODE, "-threads", str(_render_threads())]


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
    font_name: str = "Arial",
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

    cmd = _get_ffmpeg_base(bg_path) + [
        "-i", str(bg_path),
        "-i", str(audio),
        "-vf", vf,
        "-shortest",
    ] + _video_encode_args() + [str(output_path)]
    _run_render(cmd, "Instrumental video render")


def write_timing_files(timed: list[dict], work_dir: Path) -> tuple[Path, Path]:
    """Write lyrics.srt and lyrics.lrc from these timings.

    Shared by the first render and the editor re-render, so a corrected video
    never ships beside the original, out-of-date subtitles.
    """
    srt_lines = []
    for i, item in enumerate(timed):
        s, e = item["start"], item["end"]
        sh, sm, ss, sms = int(s//3600), int((s%3600)//60), int(s%60), int((s%1)*1000)
        eh, em, es, ems = int(e//3600), int((e%3600)//60), int(e%60), int((e%1)*1000)
        srt_lines.append(
            f"{i+1}\n{sh:02d}:{sm:02d}:{ss:02d},{sms:03d} --> "
            f"{eh:02d}:{em:02d}:{es:02d},{ems:03d}\n{item['text']}\n"
        )
    srt_path = work_dir / "lyrics.srt"
    srt_path.write_text("\n".join(srt_lines), encoding="utf-8")

    lrc_lines = []
    for item in timed:
        s = item["start"]
        sm, ss, scs = int(s//60), int(s%60), int((s%1)*100)
        lrc_lines.append(f"[{sm:02d}:{ss:02d}.{scs:02d}]{item['text']}")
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
    font_name: str = "Arial",
    font_size: int = 72,
    word_highlight: bool = True,
    language: str = "en",
    active_color: str = "#FFFFFF",
    upcoming_color: str = "#FF0000",
    sung_color: str = "#FFFFFF",
    lyric_style: str = "classic",
    outro_text: str = "Thanks for watching!",
    style_options: dict | None = None,
) -> None:
    """Background image + synced lyrics subtitles + audio."""
    work_dir = Path(output_path).parent
    audio = _build_audio(work_dir, Path(audio_path), Path(outro_path) if outro_path else None)
    duration = get_media_duration(audio)

    parsed = parse_lyrics(lyrics_path)
    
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
            align_json = align(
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
            # The forced aligner places every word on the audio itself, so the
            # onset-anchoring correction is only for the transcribe-then-match
            # fallbacks, which can start the first line too late.
            engine = ""
            try:
                with open(align_json, "r", encoding="utf-8") as fh:
                    engine = str(json.load(fh).get("engine", ""))
            except Exception:
                pass
            if engine in ("mms_forced_align", "forced_whisper_combo"):
                print("Forced alignment used; onset anchoring not needed.")
            else:
                try:
                    from aligners.audio_utils import detect_first_vocal_onset
                    vocal_onset = detect_first_vocal_onset(str(vocals_path))
                    if vocal_onset is not None:
                        print(f"First vocal onset on the vocal stem: {vocal_onset:.2f}s")
                        timed = _anchor_to_vocal_onset(timed, vocal_onset)
                except Exception as onset_err:
                    print(f"Vocal onset anchoring skipped: {onset_err}")
        except Exception as e:
            print(f"Alignment engine failed: {e}. Falling back to even spacing.")
            timed = assign_timestamps(parsed, duration)
    else:
        timed = assign_timestamps(parsed, duration)

    # Prevent the last lyric from staying on screen forever during an outro
    if timed:
        last_item = timed[-1]
        if "words" in last_item and last_item["words"]:
            # If we have word-level timestamps, cap the line end to shortly after the last word
            last_word_end = last_item["words"][-1]["end"]
            new_end = last_word_end + 1.0
            if new_end < last_item["end"]:
                last_item["end"] = new_end
        elif last_item["end"] - last_item["start"] > 8.0:
            # If no word-level timestamps, just cap at 8 seconds max
            last_item["end"] = last_item["start"] + 8.0

    if outro_path:
        main_dur = get_media_duration(audio_path)
        outro_dur = get_media_duration(outro_path)
        timed.append({
            "start": main_dur,
            "end": main_dur + outro_dur,
            "text": outro_text or "Thanks for watching!",
            "words": []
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

    cmd = _get_ffmpeg_base(bg_path) + [
        "-i", str(bg_path),
        "-i", str(audio),
        "-vf", vf,
        "-shortest",
    ] + _video_encode_args() + [str(output_path)]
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
    font_name: str = "Arial",
    font_size: int = 72,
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
    cmd = _get_ffmpeg_base(bg_path) + [
        "-i", str(bg_path),
        "-vf", vf,
        "-t", f"{_PREVIEW_SECONDS:.1f}",
        "-r", "24",
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
        "-crf", "28", "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-an",
        str(out_path),
    ]
    try:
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
    font_name: str = "Arial",
    font_size: int = 72,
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

    prepared = [_clean_word_timings(_retime_segment_words(segment)) for segment in segments]
    # Rewrite the timestamp files too: download-all used to pair a corrected
    # video with the original, uncorrected SRT/LRC.
    write_timing_files(prepared, work_dir)
    ass_content = generate_ass(
        prepared,
        font_name=font_name,
        font_size=font_size,
        word_highlight=word_highlight,
        active_color=active_color,
        upcoming_color=upcoming_color,
        sung_color=sung_color,
        lyric_style=lyric_style,
        style_options=style_options,
    )
    ass_path = work_dir / "_corrected.ass"
    ass_path.write_text(ass_content, encoding="utf-8")

    ass_escaped = _ass_escape_path(str(ass_path))
    base_dir_escaped = _ass_escape_path(str(Path(__file__).parent.resolve()))
    vf = f"{_VIDEO_SCALE},subtitles={ass_escaped}:fontsdir={base_dir_escaped}"

    cmd = _get_ffmpeg_base(bg_path) + [
        "-i", str(bg_path),
        "-i", str(audio_path),
        "-vf", vf,
        "-shortest",
    ] + _video_encode_args() + [str(output_path)]

    _run_render(cmd, "Corrected lyrics video render")
