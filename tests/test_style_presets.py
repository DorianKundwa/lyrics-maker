"""Named style presets: storage, validation and CRUD."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
import previews  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app.app)


@pytest.fixture
def presets_file(tmp_path, monkeypatch):
    path = tmp_path / "data" / "style_presets.json"
    monkeypatch.setattr(previews, "PRESETS_FILE", path)
    return path


def _body(**overrides):
    body = {
        "name": "Night drive",
        "style_id": "vhs",
        "style_options": {"chroma": 4, "uppercase": True},
        "font_name": "Consolas",
        "font_size": 72,
        "active_color": "#FFFFFF",
        "upcoming_color": "#FF3C64",
        "sung_color": "#FFFFFF",
    }
    body.update(overrides)
    return body


def test_create_and_list(presets_file):
    created = client.post("/api/style_presets", json=_body())
    assert created.status_code == 200
    preset = created.json()
    assert preset["id"]
    assert preset["name"] == "Night drive"
    assert preset["style_id"] == "vhs"

    listed = client.get("/api/style_presets").json()["presets"]
    assert [item["id"] for item in listed] == [preset["id"]]
    assert presets_file.is_file()
    assert list(presets_file.parent.glob("*.tmp")) == []


def test_options_are_sanitised_on_save(presets_file):
    preset = client.post("/api/style_presets", json=_body(
        style_options='{"chroma": 999, "uppercase": "yes"}',
        font_name="Evil,Bold\r\n{x}",
        font_size=999,
        active_color="javascript:alert(1)",
    )).json()
    assert preset["style_options"]["chroma"] == 8       # vhs clamps chroma
    assert preset["style_options"]["uppercase"] is True
    assert preset["font_name"] == "EvilBoldx"
    assert preset["font_size"] == 150
    assert preset["active_color"] == "#FFFFFF"


def test_unknown_style_and_blank_name_are_rejected(presets_file):
    assert client.post("/api/style_presets", json=_body(style_id="nope")).status_code == 400
    assert client.post("/api/style_presets", json=_body(name="   ")).status_code == 400
    assert not presets_file.exists()


def test_cap_is_enforced(presets_file):
    presets_file.parent.mkdir(parents=True)
    presets_file.write_text(json.dumps({
        "version": 1,
        "presets": [{"id": f"id{i}", "name": f"P{i}", "style_id": "classic"}
                    for i in range(previews._PRESETS_MAX)],
    }), encoding="utf-8")

    response = client.post("/api/style_presets", json=_body())
    assert response.status_code == 409
    assert "at most" in response.json()["error"]


def test_rename_and_delete(presets_file):
    preset = client.post("/api/style_presets", json=_body()).json()

    renamed = client.patch(f"/api/style_presets/{preset['id']}", json={"name": "  Neon nights  "})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Neon nights"

    deleted = client.delete(f"/api/style_presets/{preset['id']}")
    assert deleted.status_code == 200
    assert client.get("/api/style_presets").json()["presets"] == []
    assert client.delete(f"/api/style_presets/{preset['id']}").status_code == 404
    assert client.patch(f"/api/style_presets/{preset['id']}", json={"name": "x"}).status_code == 404


def test_rename_needs_a_name(presets_file):
    preset = client.post("/api/style_presets", json=_body()).json()
    assert client.patch(f"/api/style_presets/{preset['id']}", json={"name": " "}).status_code == 400


def test_a_corrupt_store_reads_as_empty(presets_file):
    presets_file.parent.mkdir(parents=True)
    presets_file.write_text("{not json", encoding="utf-8")
    assert client.get("/api/style_presets").json()["presets"] == []


def test_names_are_trimmed_and_capped(presets_file):
    long_name = "x" * 90
    preset = client.post("/api/style_presets", json=_body(name="  " + long_name + "  ")).json()
    assert preset["name"] == "x" * 40


def test_style_catalogue_is_unaffected(presets_file):
    assert client.get("/api/style_specs").status_code == 200
