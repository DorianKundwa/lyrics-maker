"""Lines the aligner flagged reach the Lyric Editor marked."""
import json

import app
from aligners import parse_alignment_json


def test_flagged_fragment_is_marked_with_its_timing(tmp_path):
    path = tmp_path / "align.json"
    path.write_text(json.dumps({"fragments": [
        {"begin": "1.0", "end": "2.0", "lines": ["sure"], "suspicious": False},
        {"begin": "3.0", "end": "4.0", "lines": ["unsure"], "suspicious": True},
    ]}), encoding="utf-8")

    sure, unsure = app._segments_from_timed(parse_alignment_json(str(path)))

    assert "doubtful" not in sure
    assert unsure["doubtful"] == [3.0, 4.0]
