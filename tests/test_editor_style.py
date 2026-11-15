"""The editor's style picker persists style + options through PATCH /alignment."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app.app)

SEGMENTS = [
    {"start": 0.0, "end": 1.5, "text": "hello world",
     "words": [{"start": 0.0, "end": 0.6, "text": "hello"},
               {"start": 0.6, "end": 1.5, "text": "world"}]},
    {"start": 1.5, "end": 3.0, "text": "again",
     "words": [{"start": 1.5, "end": 3.0, "text": "again"}]},
]


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "ALIGN_DIR", tmp_path)
    job_id = app._new_job_id("Artist", "Song")
    payload = {
        "segments": SEGMENTS,
        "lyric_style": "classic",
        "style_options": {"uppercase": False},
        "font_name": "Arial",
        "active_color": "#FFFFFF",
        "out_dir": str(tmp_path / "out"),
    }
    (tmp_path / f"{job_id}_alignment.json").write_text(json.dumps(payload), encoding="utf-8")
    return job_id


def test_style_and_options_are_persisted(job):
    response = client.patch(f"/alignment/{job}", json={
        "segments": SEGMENTS,
        "lyric_style": "vhs",
        "style_options": {"chroma": 99, "scanlines": 10},
    })
    assert response.status_code == 200

    saved = client.get(f"/alignment/{job}").json()
    assert saved["lyric_style"] == "vhs"
    assert saved["style_options"]["chroma"] == 8       # clamped to the VHS range
    assert saved["style_options"]["scanlines"] == 10


def test_unknown_style_is_rejected_and_nothing_is_written(job):
    response = client.patch(f"/alignment/{job}", json={
        "segments": SEGMENTS,
        "lyric_style": "not-a-style",
    })
    assert response.status_code == 400
    assert client.get(f"/alignment/{job}").json()["lyric_style"] == "classic"


def test_options_sanitise_against_the_new_style(job):
    client.patch(f"/alignment/{job}", json={"segments": SEGMENTS, "lyric_style": "karaoke_bar"})
    # bar_opacity only exists on karaoke_bar; sending it for classic is dropped.
    client.patch(f"/alignment/{job}", json={
        "segments": SEGMENTS,
        "style_options": {"bar_opacity": 40},
    })
    saved = client.get(f"/alignment/{job}").json()
    assert saved["style_options"]["bar_opacity"] == 40


def test_editor_exposes_the_shared_style_controls():
    html = (ROOT / "static" / "editor.html").read_text(encoding="utf-8")
    assert 'id="leStyleSelect"' in html
    assert 'id="leTune"' in html
    assert '/static/style_tune.js' in html
    assert '/static/lyric_editor_style.js' in html
    assert (ROOT / "static" / "style_tune.js").is_file()


def test_editor_save_payload_carries_style_fields():
    source = (ROOT / "static" / "lyric_editor_actions.js").read_text(encoding="utf-8")
    assert "lyric_style:" in source
    assert "style_options:" in source
    assert "LE.lyricStyle" in source
