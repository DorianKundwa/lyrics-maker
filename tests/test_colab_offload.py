"""The Colab option: what is sent, what comes back, and falling back when it fails."""
import asyncio
import json
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import colab_offload  # noqa: E402


@pytest.fixture
def song(tmp_path):
    audio = tmp_path / "My Song.mp3"
    audio.write_bytes(b"audio")
    out = tmp_path / "out"
    out.mkdir()
    return audio, out


def _fake_remote(seen):
    """Stands in for the VM: reads job.zip and writes the result it would send."""

    def run(work, session, on_step, cancelled):
        with zipfile.ZipFile(work / "job.zip") as archive:
            seen["names"] = archive.namelist()
            seen["job"] = json.loads(archive.read("job.json"))
            seen["lyrics"] = archive.read("lyrics.txt").decode("utf-8")
        with zipfile.ZipFile(work / "result.zip", "w") as archive:
            archive.writestr("vocals.flac", b"v")
            archive.writestr("instrumental.flac", b"i")
            if seen["job"]["engine"]:
                archive.writestr("alignment.json", '{"fragments": []}')

    return run


@pytest.fixture
def online(monkeypatch):
    monkeypatch.setattr(colab_offload, "_online", lambda: True)
    monkeypatch.setattr(colab_offload, "_to_wav", lambda src, dst: Path(dst).write_bytes(Path(src).read_bytes()))


def test_untimed_song_returns_stems_and_alignment(monkeypatch, online, song):
    audio, out = song
    seen = {}
    monkeypatch.setattr(colab_offload, "_run_remote", _fake_remote(seen))

    result = colab_offload.process_song(audio, ["one", "two"], out, engine="combo", quality="high")

    assert Path(result["vocals"]) == out / "My Song_vocals.wav"
    assert Path(result["instrumental"]) == out / "My Song_instrumental.wav"
    assert Path(result["alignment"]).read_text() == '{"fragments": []}'
    assert seen["job"] == {"audio": "song.mp3", "language": "", "model": "htdemucs_ft", "engine": "combo"}
    assert seen["lyrics"] == "one\ntwo"
    assert "aligners/forced_align_mms.py" in seen["names"]
    # Nothing secret or unrelated leaves the computer.
    assert all(n.startswith("aligners/") or n in ("song.mp3", "lyrics.txt", "job.json", "resources.py") for n in seen["names"])
    assert not (out / "_colab").exists()


@pytest.mark.parametrize("lines, engine", [([], "combo"), (["one"], "whisperx")])
def test_alignment_stays_local_when_not_wanted(monkeypatch, online, song, lines, engine):
    audio, out = song
    seen = {}
    monkeypatch.setattr(colab_offload, "_run_remote", _fake_remote(seen))

    result = colab_offload.process_song(audio, lines, out, engine=engine)

    assert result["alignment"] is None
    assert seen["job"]["engine"] is None


def test_offline_is_reported_without_trying(monkeypatch, song):
    audio, out = song
    monkeypatch.setattr(colab_offload, "_online", lambda: False)
    monkeypatch.setattr(colab_offload, "_run_remote", lambda *a: pytest.fail("must not run"))

    with pytest.raises(colab_offload.ColabUnavailable, match="no internet"):
        colab_offload.process_song(audio, ["one"], out)


def test_a_missing_result_is_a_failure_and_frees_the_gpu_slot(monkeypatch, online, song):
    audio, out = song
    monkeypatch.setattr(colab_offload, "_run_remote", lambda *a: None)

    for _ in range(2):  # the second call would hang if the lock were kept
        with pytest.raises(colab_offload.ColabUnavailable, match="incomplete"):
            colab_offload.process_song(audio, ["one"], out)
    assert not (out / "_colab").exists()


class _Process:
    def __init__(self, code, output):
        self.returncode = code
        self.stdout = iter(output)

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


@pytest.mark.parametrize("code, output, reason", [
    (11, [b"boom\n"], "no Colab GPU"),
    (13, [b"RuntimeError\n"], "work on Colab failed"),
    (124, [], "took too long"),
    (11, [b"Enter the authorization code: \n"], "not signed in"),
])
def test_script_failures_become_short_reasons(monkeypatch, tmp_path, code, output, reason):
    stopped = []
    monkeypatch.setattr(colab_offload, "_linux_command", lambda *a: list(a))
    monkeypatch.setattr(colab_offload, "_linux_path", lambda p: str(p))
    monkeypatch.setattr(colab_offload, "_stop_session", stopped.append)
    monkeypatch.setattr(colab_offload.subprocess, "Popen", lambda *a, **k: _Process(code, output))

    with pytest.raises(colab_offload.ColabUnavailable, match=reason):
        colab_offload._run_remote(tmp_path, "s1", lambda m: None, lambda: False)
    assert stopped == ["s1"]


def test_cancel_kills_the_run_and_releases_the_session(monkeypatch, tmp_path):
    stopped = []
    process = _Process(None, [])
    monkeypatch.setattr(colab_offload, "_linux_command", lambda *a: list(a))
    monkeypatch.setattr(colab_offload, "_linux_path", lambda p: str(p))
    monkeypatch.setattr(colab_offload, "_stop_session", stopped.append)
    monkeypatch.setattr(colab_offload.subprocess, "Popen", lambda *a, **k: process)

    with pytest.raises(InterruptedError):
        colab_offload._run_remote(tmp_path, "s1", lambda m: None, lambda: True)
    assert process.returncode == -9 and stopped == ["s1"]


def test_run_script_has_unix_line_endings_and_releases_the_gpu(tmp_path, song):
    audio, _ = song
    colab_offload._build_job(tmp_path, audio, ["one"], "en", "htdemucs", "combo")
    script = (tmp_path / "run.sh").read_bytes()
    assert b"\r" not in script
    assert b"trap" in script and b'stop -s "$SESSION"' in script


@pytest.mark.skipif(sys.platform != "win32", reason="drive letters are a Windows thing")
def test_windows_paths_are_translated_for_wsl():
    assert colab_offload._linux_path(Path(r"C:\a b\c.zip")) == "/mnt/c/a b/c.zip"


def test_job_runs_locally_when_colab_fails(monkeypatch, tmp_path):
    """The whole point: a broken Colab costs a warning, not the song."""
    import app as appmod
    import stem_separator

    monkeypatch.setattr(appmod, "_persist_jobs", lambda: None)
    monkeypatch.setattr(appmod, "_save_jobs_store", lambda: None)
    monkeypatch.setattr(appmod, "UPLOAD_DIR", tmp_path / "uploads")

    def broken(*a, **k):
        raise colab_offload.ColabUnavailable("there is no internet connection")

    monkeypatch.setattr(colab_offload, "process_song", broken)

    used = {}

    def local_stems(audio, engine, out, warnings, quality):
        used["local"] = True
        return str(audio), str(audio)

    monkeypatch.setattr(stem_separator, "separate_audio", local_stems)
    for name in ("generate_thumbnail", "generate_instrumental_video"):
        monkeypatch.setattr(appmod.proc, name, lambda *a, **k: None)

    def lyrics_video(*a, **k):
        used["alignment_json"] = k.get("alignment_json")
        return []

    monkeypatch.setattr(appmod.proc, "generate_lyrics_video", lyrics_video)
    monkeypatch.setattr(appmod, "_save_alignment_for_editor", lambda *a, **k: None)

    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    lyrics = tmp_path / "l.txt"
    lyrics.write_text("hello\nworld", encoding="utf-8")
    appmod._jobs["colabtest"] = {"status": "queued", "attempts": 1}
    try:
        asyncio.run(appmod._run_job(
            "colabtest", audio, lyrics, audio, None, tmp_path / "out", "t", "a", use_colab=True,
        ))
        job = appmod._jobs["colabtest"]
        assert job["status"] == "complete"
        assert used == {"local": True, "alignment_json": None}
        assert any("Colab was not used (there is no internet connection)" in w for w in job["warnings"])
    finally:
        appmod._jobs.pop("colabtest", None)


def test_job_uses_the_stems_and_alignment_from_colab(monkeypatch, tmp_path):
    import app as appmod
    import stem_separator

    monkeypatch.setattr(appmod, "_persist_jobs", lambda: None)
    monkeypatch.setattr(appmod, "_save_jobs_store", lambda: None)
    monkeypatch.setattr(appmod, "UPLOAD_DIR", tmp_path / "uploads")
    seen = {}

    def remote(audio, lines, out_dir, *, on_step, cancelled, **kwargs):
        on_step("Separating and aligning on Colab")
        seen.update(lines=lines, cancelled=cancelled())
        return {"vocals": str(tmp_path / "v.wav"), "instrumental": str(tmp_path / "i.wav"),
                "alignment": str(tmp_path / "align.json")}

    monkeypatch.setattr(colab_offload, "process_song", remote)
    monkeypatch.setattr(stem_separator, "separate_audio", lambda *a: pytest.fail("separated locally"))
    for name in ("generate_thumbnail", "generate_instrumental_video"):
        monkeypatch.setattr(appmod.proc, name, lambda *a, **k: None)

    def lyrics_video(*a, **k):
        seen.update(vocals=Path(a[2]), alignment_json=k["alignment_json"])
        return []

    monkeypatch.setattr(appmod.proc, "generate_lyrics_video", lyrics_video)
    monkeypatch.setattr(appmod, "_save_alignment_for_editor", lambda *a, **k: None)

    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    lyrics = tmp_path / "l.txt"
    lyrics.write_text("[Chorus]\nhello\nworld", encoding="utf-8")
    appmod._jobs["colabok"] = {"status": "queued", "attempts": 1}
    try:
        asyncio.run(appmod._run_job(
            "colabok", audio, lyrics, audio, None, tmp_path / "out", "t", "a", use_colab=True,
        ))
        job = appmod._jobs["colabok"]
        assert job["status"] == "complete" and not job.get("warnings")
        assert seen["lines"] == ["hello", "world"]  # section headers are not sung
        assert seen["vocals"] == tmp_path / "v.wav"
        assert seen["alignment_json"] == str(tmp_path / "align.json")
    finally:
        appmod._jobs.pop("colabok", None)


def test_precomputed_alignment_replaces_the_local_aligner(monkeypatch, tmp_path):
    import aligners
    import processor

    class Reached(BaseException):  # not swallowed by the alignment fallback
        pass

    def parse(path):
        raise Reached(path)

    monkeypatch.setattr(aligners, "align", lambda *a, **k: pytest.fail("aligned locally"))
    monkeypatch.setattr(aligners, "parse_alignment_json", parse)
    monkeypatch.setattr(processor, "_build_audio", lambda work, audio, outro: str(audio))
    monkeypatch.setattr(processor, "get_media_duration", lambda p: 20.0)
    lyrics = tmp_path / "l.txt"
    lyrics.write_text("hello", encoding="utf-8")

    with pytest.raises(Reached) as reached:
        processor.generate_lyrics_video(
            tmp_path / "bg.jpg", tmp_path / "a.mp3", tmp_path / "v.wav", lyrics,
            tmp_path / "out.mp4", alignment_json="given.json",
        )
    assert reached.value.args == ("given.json",)


def test_output_the_console_cannot_print_does_not_stall_the_run(monkeypatch, tmp_path):
    """A progress bar once killed the reader on a cp1252 console."""
    import io

    steps = []
    lines = ["LYRIC_STEP: one\n", "100%|\u2588\u2588| 5/5\n", "LYRIC_STEP: two\n"]
    process = _Process(0, [line.encode("utf-8") for line in lines])
    monkeypatch.setattr(colab_offload, "_linux_command", lambda *a: list(a))
    monkeypatch.setattr(colab_offload, "_linux_path", lambda p: str(p))
    monkeypatch.setattr(colab_offload.subprocess, "Popen", lambda *a, **k: process)
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(io.BytesIO(), encoding="cp1252"))

    colab_offload._run_remote(tmp_path, "s1", steps.append, lambda: False)

    assert steps == ["one", "two"]


def test_cancel_during_the_run_is_not_mistaken_for_a_colab_failure(monkeypatch, online, song):
    """InterruptedError is an OSError: it once became a fallback to local work."""
    audio, out = song

    def cancelled_run(*a):
        raise InterruptedError("Job cancelled by user")

    monkeypatch.setattr(colab_offload, "_run_remote", cancelled_run)

    with pytest.raises(InterruptedError):
        colab_offload.process_song(audio, ["one"], out)
