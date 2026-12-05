import wave
import pytest
from aligners import alignment_whisperx as wx


def _make_wav(path, duration=4.0, sr=16000):
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x00\x00" * int(duration * sr))


def test_repair_with_mms_fa_updates_flagged_fragment(tmp_path, monkeypatch):
    wav = tmp_path / "vocals.wav"
    _make_wav(wav, duration=6.0)

    fragments = [
        {"begin": 0.5, "end": 1.8, "lines": ["first line"], "match_ratio": 1.0},
        {"begin": 2.0, "end": 2.05, "lines": ["broken line"], "match_ratio": 0.1, "interpolated": True},
        {"begin": 4.2, "end": 5.5, "lines": ["third line"], "match_ratio": 1.0},
    ]

    def fake_mms_align_words(audio_path, lines):
        assert lines == ["broken line"]
        return [{
            "start": 0.4,
            "end": 1.6,
            "words": [
                {"word": "broken", "start": 0.4, "end": 0.9},
                {"word": "line", "start": 0.95, "end": 1.6},
            ],
        }]

    import aligners.forced_align_mms as mms_mod
    monkeypatch.setattr(mms_mod, "align_words", fake_mms_align_words)

    out = wx._repair_with_mms_fa(fragments, str(wav), 6.0)
    assert out[1]["repaired_by"] == "mms_fa"
    # Window starts at max(0, prev_end - 0.5) = 1.3, so 1.3 + 0.4 = 1.7, 1.3 + 1.6 = 2.9
    assert out[1]["begin"] == pytest.approx(1.7, abs=0.01)
    assert out[1]["end"] == pytest.approx(2.9, abs=0.01)
    assert len(out[1]["words"]) == 2
    assert out[1]["words"][0]["start"] == pytest.approx(1.7, abs=0.01)
    # Unflagged neighbors untouched
    assert "repaired_by" not in out[0]
    assert "repaired_by" not in out[2]
