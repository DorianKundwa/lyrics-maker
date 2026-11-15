"""The composed "Custom" style: one style, option-driven layout and decor."""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import lyric_styles as ls  # noqa: E402
import processor as proc  # noqa: E402

LAYOUTS = list(ls._CUSTOM_LAYOUT_BASE)
SEGMENTS = proc.preview_segments()


def _ass(**options):
    return proc.generate_ass(SEGMENTS, lyric_style="custom", style_options=options)


def _visible(ass):
    return re.sub(r"\{\\[^}]*\}", "", ass)


def test_custom_is_in_the_catalogue():
    payload = ls.style_specs_payload()
    custom = next(style for style in payload["styles"] if style["id"] == "custom")
    keys = [option["key"] for option in custom["options"]]
    assert "layout" in keys
    assert "karaoke_mode" in keys
    assert "letterbox" in keys
    # Option keys double as DOM ids in the picker, so they must stay unique.
    assert len(keys) == len(set(keys))
    assert ls.STYLE_SPECS["custom"].layout == "center"


@pytest.mark.parametrize("layout", LAYOUTS)
def test_every_layout_renders(layout):
    ass = _ass(layout=layout)
    assert "[Events]" in ass
    assert "Dialogue:" in ass
    if layout == "word":
        # One word per event, so the line is never contiguous.
        for word in ("this", "look", "motion"):
            assert word in _visible(ass)
    else:
        assert "this is how your lyrics will look" in _visible(ass)


def test_decoration_toggles_add_drawing_events():
    plain = _ass(layout="center")
    assert "\\p1" not in plain

    letterboxed = _ass(layout="center", letterbox=True)
    assert "\\p1" in letterboxed

    scanlines = _ass(layout="center", scanlines=40)
    assert "\\p1" in scanlines

    scrim = _ass(layout="center", scrim=30)
    assert "\\p1" in scrim

    bar = _ass(layout="bar", progress=True)
    assert "\\p1" in bar


def test_glow_and_chroma_are_optional():
    assert "\\blur" not in _ass(layout="neon")
    assert "\\blur" in _ass(layout="neon", glow=20)


def test_invalid_layout_and_karaoke_fall_back():
    fallback = _ass(layout="nope", karaoke_mode="nope")
    assert "Dialogue:" in fallback
    style = ls.STYLE_SPECS["custom"]
    opts = ls.sanitize_style_options("custom", {"layout": "nope", "karaoke_mode": "nope"})
    assert opts["layout"] == "center"
    assert opts["karaoke_mode"] == "sweep"
    assert style.id == "custom"


def test_composed_style_keeps_the_shared_options():
    opts = ls.sanitize_style_options("custom", {"uppercase": True, "outline": 9})
    ass = proc.generate_ass(SEGMENTS, lyric_style="custom", style_options=opts)
    assert "THIS IS HOW YOUR LYRICS WILL LOOK" in _visible(ass)


def test_other_styles_are_untouched_by_composition():
    classic = proc.generate_ass(SEGMENTS, lyric_style="classic")
    assert ls.STYLE_SPECS["classic"].layout == "center"
    assert "Dialogue:" in classic
