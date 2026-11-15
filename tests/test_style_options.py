"""Per-style fine-tune options: defaults, sanitising, rendering and transport."""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import lyric_styles as ls  # noqa: E402
import processor  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import app  # noqa: E402

SEGMENT = {
    "start": 1.0, "end": 3.0, "text": "one two",
    "words": [
        {"text": "one", "start": 1.0, "end": 1.6},
        {"text": "two", "start": 1.6, "end": 2.6},
    ],
}


def _events(ass):
    return [line for line in ass.splitlines() if line.startswith("Dialogue:")]


def _visible(line):
    return re.sub(r"\{\\[^}]*\}", "", line)


def _style_line(ass):
    return next(line for line in ass.splitlines() if line.startswith("Style: Default"))


# ── Sanitising ──────────────────────────────────────────────────────────────

def test_defaults_cover_every_style_and_option():
    for style_id, style in ls.STYLE_SPECS.items():
        defaults = ls.default_style_options(style_id)
        assert defaults, style_id
        for spec in ls._option_specs(style):
            assert spec.key in defaults, (style_id, spec.key)
            value = defaults[spec.key]
            if spec.kind == "slider":
                assert spec.minimum <= value <= spec.maximum, (style_id, spec.key)
            elif spec.kind == "select":
                assert value in {choice[0] for choice in spec.choices}


def test_values_are_clamped_to_their_range():
    options = ls.sanitize_style_options("classic", {"outline": 999, "shadow": -50})
    assert options["outline"] == 20
    assert options["shadow"] == 0


def test_unknown_keys_are_dropped():
    options = ls.sanitize_style_options("classic", {"nonsense": "x", "pop": 6})
    assert "nonsense" not in options
    assert options["pop"] == 6


def test_wrong_types_fall_back_to_defaults():
    options = ls.sanitize_style_options(
        "classic", {"pop": "lots", "uppercase": "maybe", "karaoke": 7},
    )
    assert options["pop"] == ls.default_style_options("classic")["pop"]
    assert options["uppercase"] is False
    assert options["karaoke"] is True


def test_toggles_accept_form_style_strings():
    assert ls.sanitize_style_options("classic", {"uppercase": "true"})["uppercase"] is True
    assert ls.sanitize_style_options("classic", {"karaoke": "false"})["karaoke"] is False
    assert ls.sanitize_style_options("classic", {"karaoke": "off"})["karaoke"] is False


def test_selects_ignore_unknown_choices():
    options = ls.sanitize_style_options("full_lyrics", {"rows": "9"})
    assert options["rows"] == "5"
    assert ls.sanitize_style_options("full_lyrics", {"rows": "7"})["rows"] == "7"


def test_non_dict_payloads_are_ignored():
    assert ls.sanitize_style_options("classic", None) == ls.default_style_options("classic")
    assert ls.sanitize_style_options("classic", ["pop", 4]) == ls.default_style_options("classic")


def test_parse_accepts_json_and_rejects_garbage():
    assert ls.parse_style_options("classic", '{"pop": 8}')["pop"] == 8
    assert ls.parse_style_options("classic", "") == ls.default_style_options("classic")
    with pytest.raises(ValueError):
        ls.parse_style_options("classic", "{broken")
    with pytest.raises(ValueError):
        ls.parse_style_options("classic", "[1, 2]")
    with pytest.raises(ValueError):
        ls.parse_style_options("classic", "{" + "x" * 5000 + "}")


def test_payload_is_json_ready_and_matches_the_catalogue():
    payload = ls.style_specs_payload()
    assert [style["id"] for style in payload["styles"]] == list(ls.STYLE_SPECS)
    for style in payload["styles"]:
        assert style["label"] and style["desc"]
        assert style["options"]
        for option in style["options"]:
            assert option["key"] and option["label"]
            assert option["kind"] in ("slider", "toggle", "select")
            if option["kind"] == "select":
                assert option["choices"]


# ── Rendering ───────────────────────────────────────────────────────────────

def test_uppercase_changes_the_rendered_words():
    ass = ls.generate_ass([SEGMENT], lyric_style="minimal",
                          style_options={"uppercase": True})
    assert "ONE TWO" in _visible(ass)


def test_outline_override_changes_the_style_header():
    default = _style_line(ls.generate_ass([SEGMENT], lyric_style="classic"))
    thick = _style_line(ls.generate_ass([SEGMENT], lyric_style="classic",
                                        style_options={"outline": 16}))
    assert default != thick
    assert ",1,16," in thick


def test_karaoke_can_be_switched_off():
    ass = ls.generate_ass([SEGMENT], lyric_style="classic",
                          style_options={"karaoke": False})
    assert "\\kf" not in ass
    assert "one two" in ass


def test_neon_glow_zero_drops_the_glow_layers():
    ass = ls.generate_ass([SEGMENT], lyric_style="neon", style_options={"glow": 0})
    assert len(_events(ass)) == 1
    layered = ls.generate_ass([SEGMENT], lyric_style="neon", style_options={"glow": 30})
    assert len(_events(layered)) == 3


def test_bar_opacity_reaches_the_decor_rectangle():
    clear = ls.generate_ass([SEGMENT], lyric_style="karaoke_bar",
                            style_options={"bar_opacity": 0})
    solid = ls.generate_ass([SEGMENT], lyric_style="karaoke_bar",
                            style_options={"bar_opacity": 100})
    assert "\\1a&HFF&" in clear
    assert "\\1a&H00&" in solid


def test_teleprompter_row_count_changes_the_number_of_rows():
    lines = [dict(SEGMENT, start=1.0 + i, end=2.0 + i, text=f"line {i}", words=[])
             for i in range(9)]
    three = ls.generate_ass(lines, lyric_style="full_lyrics",
                            style_options={"rows": "3"})
    seven = ls.generate_ass(lines, lyric_style="full_lyrics",
                            style_options={"rows": "7"})
    assert len(_events(three)) < len(_events(seven))


def test_nudges_move_the_text_inside_the_frame():
    ass = ls.generate_ass([SEGMENT], lyric_style="classic",
                          style_options={"nudge_x": 60, "nudge_y": -80})
    assert "\\pos(1020,460)" in ass


def test_nudges_are_clamped_to_the_safe_area():
    ass = ls.generate_ass([SEGMENT], lyric_style="classic",
                          style_options={"nudge_y": 2000})
    y = int(re.search(r"\\pos\(\d+,(\d+)\)", ass).group(1))
    assert ls._SAFE_T <= y <= ls._SAFE_B


def test_fine_tune_survives_a_rerender(monkeypatch, tmp_path):
    def fake_run(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"mp4")
        return __import__("subprocess").CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(processor.subprocess, "run", fake_run)
    bg = tmp_path / "bg.jpg"; bg.write_bytes(b"img")
    audio = tmp_path / "a.wav"; audio.write_bytes(b"audio")
    out = tmp_path / "out"; out.mkdir()

    processor.rerender_lyrics_video(
        str(bg), str(audio), [dict(SEGMENT)], str(out / "corrected.mp4"),
        lyric_style="classic", style_options={"uppercase": True, "outline": 12},
    )

    ass = (out / "_corrected.ass").read_text(encoding="utf-8")
    assert "ONE TWO" in _visible(ass)
    assert ",1,12," in _style_line(ass)


# ── Transport ───────────────────────────────────────────────────────────────

client = TestClient(app.app)


def _reject(payload):
    files = {"audio": ("song.mp3", b"not-really-audio", "audio/mpeg")}
    data = {"lyrics_text": "one\ntwo", "lyric_style": "classic", **payload}
    return client.post("/api/process", files=files, data=data)


def test_malformed_style_options_are_rejected_with_a_readable_error():
    response = _reject({"style_options": "{oops"})
    assert response.status_code == 400
    assert "Style options" in response.json()["error"]


def test_non_object_style_options_are_rejected():
    response = _reject({"style_options": "[1,2,3]"})
    assert response.status_code == 400


def test_batch_endpoint_rejects_malformed_options_too():
    files = [
        ("audios", ("one.mp3", b"audio", "audio/mpeg")),
        ("lyrics_files", ("one.lrc", b"[00:01.00]one", "text/plain")),
    ]
    data = {"style_options": "{broken"}
    response = client.post("/api/process/batch", files=files, data=data)
    assert response.status_code == 400
    assert "Style options" in response.json()["error"]


def test_style_specs_endpoint_serves_every_style():
    response = client.get("/api/style_specs")
    assert response.status_code == 200
    payload = response.json()
    assert [style["id"] for style in payload["styles"]] == list(ls.STYLE_SPECS)
