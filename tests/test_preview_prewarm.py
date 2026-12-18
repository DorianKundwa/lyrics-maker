"""The startup prewarm renders default samples without getting in the way."""
import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
import previews  # noqa: E402


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(previews, "PREVIEW_DIR", tmp_path)
    monkeypatch.setattr(previews, "_preview_locks", {})
    monkeypatch.setattr(previews, "_preview_gate", None)
    monkeypatch.setattr(previews, "_preview_waiting", 0)
    monkeypatch.setattr(previews, "_preview_pruned", True)
    monkeypatch.setattr(app, "_jobs", {})
    bg = tmp_path / "_assets" / "sample_bg.jpg"
    bg.parent.mkdir(parents=True)
    bg.write_bytes(b"img")
    monkeypatch.setattr(previews, "_preview_assets", lambda: bg)

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(app.asyncio, "sleep", no_sleep)
    return tmp_path


@pytest.fixture
def renders(monkeypatch):
    calls = []

    def fake_render(bg, out_path, **kwargs):
        calls.append(kwargs.get("lyric_style"))
        Path(out_path).write_bytes(b"mp4" * 2000)
        return Path(out_path)

    monkeypatch.setattr(app.proc, "render_style_preview", fake_render)
    return calls


def test_off_switch_skips_everything(env, renders, monkeypatch):
    monkeypatch.setenv("PREVIEW_PREWARM", "0")
    asyncio.run(previews._prewarm_previews(app._jobs))
    assert renders == []


def test_every_style_is_rendered_once(env, renders, monkeypatch):
    monkeypatch.setenv("PREVIEW_PREWARM", "1")
    asyncio.run(previews._prewarm_previews(app._jobs))
    assert sorted(renders) == sorted(app.proc.STYLE_SPECS)
    assert len(list((env / "v1").glob("*.mp4"))) == len(app.proc.STYLE_SPECS)
    assert list((env / "tmp").glob("*")) == []


def test_cached_samples_are_skipped(env, renders, monkeypatch):
    monkeypatch.setenv("PREVIEW_PREWARM", "1")
    asyncio.run(previews._prewarm_previews(app._jobs))
    first = len(renders)
    asyncio.run(previews._prewarm_previews(app._jobs))
    assert len(renders) == first


def test_a_running_job_stops_the_prewarm(env, renders, monkeypatch):
    monkeypatch.setenv("PREVIEW_PREWARM", "1")
    monkeypatch.setattr(app, "_jobs", {"job-1": {"status": "running"}})
    asyncio.run(previews._prewarm_previews(app._jobs))
    assert renders == []


def test_one_failure_does_not_stop_the_rest(env, monkeypatch):
    monkeypatch.setenv("PREVIEW_PREWARM", "1")
    seen = []

    def flaky(bg, out_path, **kwargs):
        seen.append(kwargs.get("lyric_style"))
        if len(seen) == 1:
            raise RuntimeError("boom")
        Path(out_path).write_bytes(b"mp4" * 2000)
        return Path(out_path)

    monkeypatch.setattr(app.proc, "render_style_preview", flaky)
    asyncio.run(previews._prewarm_previews(app._jobs))

    assert len(seen) == len(app.proc.STYLE_SPECS)
    assert len(list((env / "v1").glob("*.mp4"))) == len(app.proc.STYLE_SPECS) - 1
