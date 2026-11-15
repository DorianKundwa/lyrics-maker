"""Job ids reach the filesystem, so traversal attempts must be rejected early."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app.app)

# Windows decodes %5C inside a single path segment, so `..\..\x` used to escape
# the alignments folder even without a URL slash. `%2F` is stopped earlier by the
# router (404); both outcomes mean the request never touches the filesystem.
# A bare `..` is normalised away by the client/router before the handler runs.
TRAVERSAL_IDS = ["..%5C..%5Csecret", "..%2F..%2Fsecret", "%2E%2E%5Cwin"]


def _rejected(response, bad: str) -> None:
    assert response.status_code in (400, 404), f"{bad} -> {response.status_code}"
    assert response.status_code != 200


def test_alignment_read_rejects_traversal_ids():
    for bad in TRAVERSAL_IDS:
        _rejected(client.get(f"/alignment/{bad}"), bad)


def test_alignment_audio_rejects_traversal_ids():
    for bad in TRAVERSAL_IDS:
        _rejected(client.get(f"/api/alignment_audio/{bad}"), bad)


def test_alignment_write_rejects_traversal_ids():
    for bad in TRAVERSAL_IDS:
        _rejected(client.patch(f"/alignment/{bad}", json={"segments": []}), bad)


def test_rerender_rejects_traversal_ids():
    for bad in TRAVERSAL_IDS:
        _rejected(client.post(f"/rerender/{bad}"), bad)


def test_well_formed_unknown_id_is_a_404_not_a_traversal():
    assert client.get("/alignment/Unheard_Of_Song_1234abcd").status_code == 404


def test_generated_ids_pass_validation():
    assert app._valid_job_id(app._new_job_id("Test Artist", "Some Song"))
    assert not app._valid_job_id("../escape")
    assert not app._valid_job_id("a/b")
    assert not app._valid_job_id("a\\b")
    assert not app._valid_job_id("")


def test_status_payload_hides_absolute_paths(monkeypatch):
    monkeypatch.setattr(app, "_jobs", {
        "job1": {
            "status": "running",
            "progress": 10,
            "alignment_path": "C:/Users/admin/secret/alignment.json",
            "stem_paths": {"vocals": "C:/Users/admin/secret/vocals.wav"},
        },
    })

    data = client.get("/api/status/job1").json()

    assert "alignment_path" not in data
    assert "stem_paths" not in data
