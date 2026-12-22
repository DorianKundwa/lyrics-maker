"""Finished videos outlive their uploads."""
import os
import time

import app


def test_outputs_kept_a_week_uploads_an_hour(monkeypatch, tmp_path):
    outputs, uploads = tmp_path / "outputs", tmp_path / "uploads"
    monkeypatch.setattr(app, "OUTPUT_DIR", outputs)
    monkeypatch.setattr(app, "UPLOAD_DIR", uploads)
    monkeypatch.setattr(app, "_jobs", {})
    monkeypatch.setattr(app, "_persist_jobs", lambda: None)
    monkeypatch.setattr(app, "_prune_style_previews", lambda now: 0)
    for base in (outputs, uploads):
        for name, days in (("recent", 2), ("old", 8)):
            folder = base / name
            folder.mkdir(parents=True)
            stamp = time.time() - days * 24 * 3600
            os.utime(folder, (stamp, stamp))

    app._cleanup_old_outputs()

    assert [p.name for p in outputs.iterdir()] == ["recent"]
    assert list(uploads.iterdir()) == []
