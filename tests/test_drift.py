from aligners.forced_align_mms import drifted_sections

LINES = [["one", "two", "three"], ["four", "five", "six"], ["seven", "eight", "nine"]]
HEARD = [{"word": w, "start": s, "end": s + 0.4} for w, s in zip(
    "one two three four five six seven eight nine".split(),
    (10, 11, 12, 30, 31, 32, 50, 51, 52))]


def _times(*starts):
    return [[s, s + 0.4] for s in starts]


def test_timing_that_agrees_with_the_voice_is_left_alone():
    assert drifted_sections(LINES, _times(10, 11, 12, 30, 31, 32, 50, 51, 52), HEARD, 200) is None


def test_slipped_timing_is_fenced_at_the_heard_line_starts():
    sections = drifted_sections(LINES, _times(10, 11, 12, 13, 14, 15, 16, 17, 18), HEARD, 200)
    assert [(a, b) for a, b, _, _ in sections] == [(0, 1), (1, 2), (2, 3)]
    assert [round(start, 1) for _, _, start, _ in sections] == [0.0, 29.5, 49.5]
    assert sections[-1][3] < 60  # not stretched into the silent rest of the file
