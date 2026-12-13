"""Regression tests for bugs found in the project audit."""
import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
import lyric_styles  # noqa: E402
import processor  # noqa: E402
from aligners.alignment_whisperx import _norm_word  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app.app)

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


@pytest.mark.parametrize("artist,title", [
    ("Beyoncé", "Halo"),
    ("Bad Bunny", "Mónaco"),
    ("AC/DC", "T.N.T."),
    ("", "(Intro)"),
    ("Кино", "Группа крови"),
    ("A" * 150, "B" * 150),
    ("..", ".."),
])
def test_ids_built_from_any_song_name_are_accepted(artist, title):
    job_id = app._new_job_id(artist, title)

    assert app._valid_job_id(job_id), job_id
    assert len(job_id) < 120


@pytest.mark.parametrize("bad", ["", ".", "..", "a/b", "a\\b", "C:x", "a\n"])
def test_path_like_ids_are_still_rejected(bad):
    assert not app._valid_job_id(bad)


def test_foreign_host_header_is_refused():
    assert client.get("/api/jobs", headers={"host": "evil.example"}).status_code == 403
    assert client.get("/api/jobs", headers={"host": "127.0.0.1:8000"}).status_code == 200
    assert client.get("/api/jobs", headers={"host": "localhost:51234"}).status_code == 200


def test_cancelling_a_queued_job_takes_effect_at_once(monkeypatch):
    monkeypatch.setattr(app, "_jobs", {"j": {"status": "queued"}})
    monkeypatch.setattr(app, "_persist_jobs", lambda: None)

    assert client.delete("/api/jobs/j").json()["status"] == "cancelled"
    assert app._jobs["j"]["error_code"] == "cancelled"


def test_cancelled_job_releases_its_slot_without_running(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "_jobs", {"j": {"status": "error", "error_code": "cancelled"}})
    released = []

    class Gate:
        async def acquire(self):
            return 0

        async def release(self, slot):
            released.append(slot)

    monkeypatch.setattr(app, "_get_gate", lambda: Gate())
    asyncio.run(app._run_job("j", "a.mp3", "l.txt", "b.jpg", None, tmp_path, "", ""))

    assert released == [0]
    assert app._jobs["j"]["status"] == "error"


def test_srt_cues_become_timed_lines(tmp_path):
    path = tmp_path / "song.srt"
    path.write_text(
        "1\n00:00:05,000 --> 00:00:08,000\n<i>First line</i>\n\n"
        "2\n00:00:12,500 --> 00:00:14,000\nSecond\nline\n",
        encoding="utf-8",
    )

    assert processor.parse_timed_lyrics(path) == [
        (5.0, 8.0, "First line"), (12.5, 14.0, "Second line"),
    ]
    timed = processor.assign_timestamps(processor.parse_timed_lyrics(path), 60.0)
    assert [(t["start"], t["end"]) for t in timed] == [(5.0, 8.0), (12.5, 14.0)]


def test_blank_lrc_line_ends_the_line_before_it(tmp_path):
    path = tmp_path / "song.lrc"
    path.write_text("[00:05.00]one\n[00:08.00]\n[00:40.00]two\n", encoding="utf-8")

    timed = processor.assign_timestamps(processor.parse_timed_lyrics(path), 60.0)

    assert [(t["start"], t["end"]) for t in timed] == [(5.0, 8.0), (40.0, 60.0)]


def test_subtitle_files_round_times_and_keep_one_line_per_cue(tmp_path):
    processor.write_timing_files([{"start": 2.3, "end": 59.9999, "text": "a\nb"}], tmp_path)

    assert "00:00:02,300 --> 00:01:00,000\na b" in (tmp_path / "lyrics.srt").read_text("utf-8")
    assert (tmp_path / "lyrics.lrc").read_text("utf-8").strip() == "[00:02.30]a b"


def test_line_break_in_text_does_not_split_the_dialogue():
    ass = lyric_styles.generate_ass(
        [{"start": 1.0, "end": 3.0, "text": "first\nsecond", "words": []}]
    )

    assert "first second" in ass or all(w in ass for w in ("first", "second"))
    assert not any(line.startswith("second") for line in ass.splitlines())


def test_words_in_other_scripts_are_still_comparable():
    assert _norm_word("Привет,") == "привет"
    assert _norm_word("Canción") == "cancion"
    assert _norm_word("こんにちは！") == "こんにちは"
    assert _norm_word("が") != _norm_word("か")


def test_long_or_hidden_upload_names_are_made_safe():
    name = app._safe("..." + "x" * 300 + ".mp3", "audio")

    assert name.endswith(".mp3") and len(name) <= 80 and not name.startswith(".")


@needs_ffmpeg
def test_video_background_render_ends_and_uses_the_song_audio(tmp_path):
    background = tmp_path / "bg.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-f", "lavfi", "-i", "testsrc=s=320x180:d=1",
         "-f", "lavfi", "-i", "sine=f=300:d=1",
         "-pix_fmt", "yuv420p", str(background)],
        check=True, timeout=60,
    )
    song = tmp_path / "song.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=2000:d=2", str(song)],
        check=True, timeout=60,
    )

    out = tmp_path / "out.mp4"
    cmd = [*processor._render_inputs(background, song),
           "-vf", processor._VIDEO_SCALE, *processor._output_limits(song),
           "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(out)]
    subprocess.run(cmd, check=True, timeout=120, capture_output=True)

    assert processor.get_media_duration(out) == pytest.approx(2.0, abs=0.2)
    level = subprocess.run(
        ["ffmpeg", "-i", str(out), "-af", "bandpass=f=2000:width_type=h:w=100,volumedetect",
         "-f", "null", "-"],
        capture_output=True, text=True, timeout=60,
    ).stderr
    mean = float(level.split("mean_volume:")[1].split("dB")[0])
    assert mean > -35, "the song's 2 kHz tone should be the soundtrack"


@needs_ffmpeg
def test_thumbnail_accepts_a_video_background(tmp_path):
    background = tmp_path / "bg.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", "testsrc=s=320x180:d=1", "-pix_fmt", "yuv420p", str(background)],
        check=True, timeout=60,
    )

    processor.generate_thumbnail(background, tmp_path / "thumb.jpg", "Title", "Artist")

    assert (tmp_path / "thumb.jpg").stat().st_size > 0


def test_editor_background_is_served_from_the_editors_copy(tmp_path, monkeypatch):
    background = tmp_path / "background.jpg"
    background.write_bytes(b"jpeg-bytes")
    (tmp_path / "j_alignment.json").write_text(
        json.dumps({"bg_path": str(background), "segments": []}), encoding="utf-8"
    )
    monkeypatch.setattr(app, "ALIGN_DIR", tmp_path)

    assert client.get("/api/alignment_bg/j").content == b"jpeg-bytes"
    assert client.get("/api/alignment_bg/unknown").status_code == 404


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_editor_keeps_word_timings_through_edits():
    result = subprocess.run(
        ["node", str(ROOT / "tests" / "editor_words_check.js")],
        capture_output=True, text=True, timeout=60,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def _realign(tmp_path, monkeypatch, fragments, engine_name=None):
    import aligners

    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"x")
    segments = [{"start": 1.0, "end": 2.0, "text": "one two", "y_offset": 40}]
    (tmp_path / "j_alignment.json").write_text(
        json.dumps({"audio_path": str(audio), "segments": segments}), encoding="utf-8"
    )
    monkeypatch.setattr(app, "ALIGN_DIR", tmp_path)

    def fake(name, audio_path, lyrics_path, output_json, language):
        data = {"fragments": fragments}
        if engine_name:
            data["engine"] = engine_name
        Path(output_json).write_text(json.dumps(data), encoding="utf-8")
        return output_json

    monkeypatch.setattr(aligners, "_run_engine", fake)
    return client.post("/api/realign/j", json={"engine": "forced", "segments": segments})


def test_realign_returns_the_engines_lines(tmp_path, monkeypatch):
    reply = _realign(tmp_path, monkeypatch, [
        {"begin": "1.500", "end": "2.500", "lines": ["one two"],
         "words": [{"text": "one", "start": 1.5, "end": 2.0},
                   {"text": "two", "start": 2.0, "end": 2.5}]},
    ], "mms_forced_align")

    (segment,) = reply.json()["segments"]
    assert (segment["start"], segment["end"], segment["text"]) == (1.5, 2.5, "one two")
    assert segment["y_offset"] == 40 and len(segment["words"]) == 2


@pytest.mark.parametrize("fragments,engine", [
    ([], None),
    ([{"begin": "0.0", "end": "9.0", "lines": ["one two"], "words": []}], "heuristic"),
])
def test_realign_never_replaces_lines_with_nothing_or_guesses(tmp_path, monkeypatch, fragments, engine):
    reply = _realign(tmp_path, monkeypatch, fragments, engine)

    assert reply.status_code == 500
    assert not (tmp_path / "j_alignment_corrected.json").exists()


def test_whisperx_marks_unheard_lines_for_repair():
    from aligners.alignment_whisperx import _map_asr_words_to_lyrics, _needs_mms_repair

    asr = [{"word": "hello", "start": 1.0, "end": 1.4},
           {"word": "there", "start": 1.5, "end": 1.9}]
    heard, unheard = _map_asr_words_to_lyrics(asr, ["hello there", "completely different"], 30.0)

    assert not _needs_mms_repair(heard)
    assert _needs_mms_repair(unheard)
