"""Animated overlays are ASS events, burned in together with the lyrics."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import lyric_styles  # noqa: E402
import video_effects  # noqa: E402

LINES = [{"start": 1.0, "end": 3.0, "text": "hello there", "words": []}]


def _seconds(stamp: str) -> float:
    hours, minutes, seconds = stamp.split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


@pytest.mark.parametrize("name", list(video_effects.EFFECTS))
def test_each_effect_fills_the_video_and_stays_inside_it(name):
    events = video_effects.effect_events(name, 30.0)
    spans = [(_seconds(e.split(",")[1]), _seconds(e.split(",")[2])) for e in events]

    assert spans and all(0 <= start < end <= 30.0 for start, end in spans)
    assert min(start for start, _ in spans) == 0.0
    assert max(end for _, end in spans) == 30.0
    assert events == video_effects.effect_events(name, 30.0), "re-renders must match"


def test_amount_changes_how_much_is_on_screen_and_long_songs_are_capped():
    few = video_effects.effect_events("snow", 60, amount=10)
    many = video_effects.effect_events("snow", 60, amount=100)

    assert len(many) > 5 * len(few)
    assert len(video_effects.effect_events("rain", 3600, amount=100)) <= video_effects.MAX_EVENTS


def test_effect_is_off_by_default_and_drawn_under_the_lyrics():
    plain = lyric_styles.generate_ass(LINES, total_duration=10)
    snowy = lyric_styles.generate_ass(LINES, total_duration=10, style_options={"effect": "snow"})

    assert "\\p1" not in plain
    dialogues = [line for line in snowy.splitlines() if line.startswith("Dialogue:")]
    assert "\\p1" in dialogues[0] and "hello there" in dialogues[-1]


@pytest.mark.parametrize("name", ["", "none", "lava"])
def test_unknown_effects_draw_nothing(name):
    assert video_effects.effect_events(name, 10) == []
