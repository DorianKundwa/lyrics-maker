"""Every lyric style must produce valid, in-frame, deterministic ASS events."""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import lyric_styles as ls  # noqa: E402

SEGMENTS = [
    {
        "start": 1.0, "end": 3.0, "text": "one two three",
        "words": [
            {"text": "one", "start": 1.0, "end": 1.5},
            {"text": "two", "start": 1.5, "end": 2.2},
            {"text": "three", "start": 2.2, "end": 2.9},
        ],
    },
    {
        "start": 3.5, "end": 5.0, "text": "four five",
        "words": [
            {"text": "four", "start": 3.5, "end": 4.2},
            {"text": "five", "start": 4.2, "end": 4.9},
        ],
    },
    {"start": 5.5, "end": 6.5, "text": "last line", "words": []},
]

STYLE_IDS = list(ls.STYLE_SPECS)


def _lyric_events(ass):
    return [
        line for line in ass.splitlines()
        if line.startswith("Dialogue:") and "\\p1" not in line
    ]


def _visible(line):
    """Event text with karaoke and other override tags removed."""
    return re.sub(r"\{\\[^}]*\}", "", line)


def _decor_events(ass):
    return [
        line for line in ass.splitlines()
        if line.startswith("Dialogue:") and "\\p1" in line
    ]


def _positions(ass):
    points = []
    for line in _lyric_events(ass):
        for match in re.finditer(r"\\pos\((-?\d+),(-?\d+)\)", line):
            points.append((int(match.group(1)), int(match.group(2))))
        for match in re.finditer(
            r"\\move\((-?\d+),(-?\d+),(-?\d+),(-?\d+)", line
        ):
            # Only the resting point: slides may start off-screen by design.
            points.append((int(match.group(3)), int(match.group(4))))
    return points


@pytest.mark.parametrize("style_id", STYLE_IDS)
def test_style_renders_every_lyric_inside_the_safe_area(style_id):
    ass = ls.generate_ass(SEGMENTS, lyric_style=style_id, total_duration=7.0)

    events = _lyric_events(ass)
    assert events, style_id
    joined = " ".join(_visible(line) for line in events)
    for text in ("one two three", "four five", "last line"):
        shown = text.upper() if ls.STYLE_SPECS[style_id].uppercase else text
        # Word-at-a-time styles split the line across events, so check words.
        for token in shown.split():
            assert token in joined, (style_id, text)

    for x, y in _positions(ass):
        assert ls._SAFE_L <= x <= ls._SAFE_R, (style_id, x)
        assert ls._SAFE_T <= y <= ls._SAFE_B, (style_id, y)


@pytest.mark.parametrize("style_id", STYLE_IDS)
def test_style_uses_the_karaoke_mode_it_declares(style_id):
    ass = ls.generate_ass(SEGMENTS, lyric_style=style_id, total_duration=7.0)
    mode = ls.STYLE_SPECS[style_id].karaoke

    if mode == "none":
        assert "\\kf" not in ass and not re.search(r"\\k\d", ass), style_id
    elif mode == "sweep":
        assert "\\kf" in ass, style_id
    else:
        assert "\\kf" not in ass and re.search(r"\\k\d", ass), style_id


@pytest.mark.parametrize("style_id", STYLE_IDS)
def test_style_output_is_deterministic(style_id):
    first = ls.generate_ass(SEGMENTS, lyric_style=style_id, total_duration=7.0)
    second = ls.generate_ass(SEGMENTS, lyric_style=style_id, total_duration=7.0)
    assert first == second


@pytest.mark.parametrize("style_id", STYLE_IDS)
def test_style_braces_are_balanced(style_id):
    ass = ls.generate_ass(SEGMENTS, lyric_style=style_id, total_duration=7.0)
    for line in ass.splitlines():
        if line.startswith("Dialogue:"):
            assert line.count("{") == line.count("}"), (style_id, line)


def test_editor_offsets_move_lyrics_but_not_decorations():
    base = ls.generate_ass(SEGMENTS, lyric_style="karaoke_bar", total_duration=7.0)
    shifted_segments = [dict(segment, x_offset=45, y_offset=35) for segment in SEGMENTS]
    shifted = ls.generate_ass(shifted_segments, lyric_style="karaoke_bar", total_duration=7.0)

    assert _decor_events(base) == _decor_events(shifted)
    assert _lyric_events(base) != _lyric_events(shifted)


def test_word_pop_shows_one_word_at_a_time():
    ass = ls.generate_ass(SEGMENTS, lyric_style="word_pop", total_duration=7.0)
    visible = [_visible(line).split(",")[-1].strip() for line in _lyric_events(ass)]
    assert visible[:3] == ["ONE", "TWO", "THREE"]


def test_neon_stacks_a_glow_and_a_core_layer():
    ass = ls.generate_ass(SEGMENTS, lyric_style="neon", total_duration=7.0)
    first = [line for line in _lyric_events(ass) if "one two three" in _visible(line)]
    assert len(first) == 3  # outer glow, inner glow, crisp core
    assert sum("\\blur" in line for line in first) == 2


def test_quote_card_draws_scrim_and_rules():
    ass = ls.generate_ass(SEGMENTS, lyric_style="quote", total_duration=7.0)
    decor = _decor_events(ass)
    assert len(decor) >= 3  # one scrim plus two rules for the first line
    assert sum("\\p1" in line for line in decor) == len(decor)


def test_cinematic_draws_letterbox_bars_for_the_whole_video():
    ass = ls.generate_ass(SEGMENTS, lyric_style="cinematic", total_duration=7.0)
    letterbox = [line for line in _decor_events(ass) if "0:00:00.00" in line]
    assert len(letterbox) == 2
    assert all("0:00:07.00" in line for line in letterbox)


def test_vhs_layers_a_chromatic_split():
    ass = ls.generate_ass(SEGMENTS, lyric_style="vhs", total_duration=7.0)
    first = [line for line in _lyric_events(ass) if "one two three" in _visible(line)]
    assert len(first) == 3
    assert sum("\\1c&H0000FF&" in line for line in first) == 1
    assert sum("\\1c&HFFFF00&" in line for line in first) == 1


def test_unknown_style_falls_back_to_classic():
    ass = ls.generate_ass(SEGMENTS, lyric_style="not-a-style", total_duration=7.0)
    assert ass == ls.generate_ass(SEGMENTS, lyric_style="classic", total_duration=7.0)


def test_stacked_style_previews_the_next_line():
    ass = ls.generate_ass(SEGMENTS, lyric_style="stacked", total_duration=7.0)
    first = [line for line in _lyric_events(ass) if "four five" in line]
    assert first, "the next line should be previewed while the current one plays"


def test_default_font_is_nedo_and_size_is_90():
    ass = ls.generate_ass(SEGMENTS, lyric_style="classic", total_duration=7.0)
    assert "Style: Default,NEDO,90" in ass


def test_nedo_font_resolves_to_bundled_file():
    path = ls._lyric_font_path("NEDO")
    assert path.lower().endswith("nedo.ttf")
    assert Path(path).exists()
