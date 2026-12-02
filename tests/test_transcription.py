import os
import sys
import types

import pytest

# Add src to path to import transcription
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

# Other test modules (e.g. test_processor) stub out ``transcription`` in
# ``sys.modules`` to keep their imports lightweight. Drop any such stub so we
# always exercise the real module here, regardless of collection order.
sys.modules.pop("transcription", None)
import transcription  # noqa: E402


def _fake_audio_features():
    return {
        "volume": {"level": "normal", "value": 0.2},
        "characteristics": {
            "intensity": "normal",
            "zero_crossing_rate": 0.1,
            "spectral_centroid": 1000.0,
        },
    }


class _FakeSegment:
    def __init__(self, start, end, text):
        self.start = start
        self.end = end
        self.text = text


class _FakeModel:
    """Stand-in for a faster-whisper model / batched pipeline."""

    def __init__(self):
        self.calls = []

    def transcribe(self, audio_path, **kwargs):
        self.calls.append(kwargs)
        return iter([_FakeSegment(0.0, 1.0, "hello")]), object()


def _enhanced(start, end, text):
    return {
        "start": start,
        "end": end,
        "text": text,
        "audio_features": _fake_audio_features(),
    }


def _segments_from_texts(texts, seg_len=5.0):
    """Contiguous fake enhanced segments, one per text, each ``seg_len`` long."""
    return [
        _enhanced(i * seg_len, (i + 1) * seg_len, text) for i, text in enumerate(texts)
    ]


def _talking_heads(n, sentence_ends=()):
    """``n`` 5 s segments of filler speech, ending a sentence at ``sentence_ends``.

    ``sentence_ends`` holds segment indices whose text ends with a full stop.
    """
    return _segments_from_texts(
        [f"and then we go on" + ("." if i in sentence_ends else "") for i in range(n)]
    )


def _durations(clips):
    return [round(clip["end"] - clip["start"], 6) for clip in clips]


def test_group_segments_spreads_durations():
    # 48 x 5 s segments = 240 s of speech, sentences ending at 65 s, 135 s
    # and 210 s. The old algorithm would return four ~60 s clips.
    segments = _talking_heads(48, sentence_ends={12, 26, 41, 47})
    clips = transcription.group_segments(segments, 60, max_duration=120)

    durations = _durations(clips)
    full_clips = durations[:-1]  # the tail may be shorter than the minimum
    assert full_clips == [65, 70, 75]
    assert all(60 <= d <= 120 for d in full_clips)
    assert max(full_clips) - min(full_clips) >= 10
    # Nothing is lost: clips tile the input exactly, text included.
    assert clips[0]["start"] == 0.0
    assert clips[-1]["end"] == 240.0
    assert " ".join(c["text"] for c in clips) == " ".join(s["text"] for s in segments)


def test_group_segments_cuts_at_sentence_boundary():
    segments = _talking_heads(20, sentence_ends={11})
    clips = transcription.group_segments(segments, 60, max_duration=120)

    assert _durations(clips) == [60, 40]
    assert clips[0]["text"].endswith("go on.")
    assert clips[1]["start"] == 60.0


def test_group_segments_caps_at_max_duration():
    # No sentence boundary anywhere: clips must not run past the cap.
    segments = _talking_heads(30)
    clips = transcription.group_segments(segments, 60, max_duration=120)

    assert _durations(clips) == [120, 30]


def test_group_segments_max_equals_min_matches_old_behavior():
    # max_duration == min_duration is the old greedy algorithm: cut the
    # moment the minimum is reached, sentence boundaries ignored.
    segments = _talking_heads(24, sentence_ends={5, 11, 17})
    clips = transcription.group_segments(segments, 60, max_duration=60)

    assert _durations(clips) == [60, 60]


def test_group_segments_flushes_short_tail():
    # Sentence ends exactly at the minimum, so the first clip is cut at
    # 60 s and the remaining 5 s are flushed as a short tail clip.
    segments = _talking_heads(13, sentence_ends={11})
    clips = transcription.group_segments(segments, 60, max_duration=120)

    assert _durations(clips) == [60, 5]


def test_group_segments_waits_for_sentence_end_past_minimum():
    # No sentence boundary and no cap hit: the clip keeps growing past the
    # minimum instead of being cut at it.
    segments = _talking_heads(13)
    clips = transcription.group_segments(segments, 60, max_duration=120)

    assert _durations(clips) == [65]


def test_group_segments_empty_and_invalid_window():
    assert transcription.group_segments([], 60) == []
    with pytest.raises(ValueError):
        transcription.group_segments(_talking_heads(2), 60, max_duration=30)


def test_group_segments_default_max_is_twice_min():
    segments = _talking_heads(30)
    clips = transcription.group_segments(segments, 60)

    assert _durations(clips) == [120, 30]


def test_transcribe_with_features_groups_into_window(monkeypatch):
    """End to end: fake Whisper segments flow through the new grouping."""
    monkeypatch.setattr(transcription, "transcription_engine", "faster-whisper")
    monkeypatch.setattr(transcription, "batched", False)
    monkeypatch.setattr(transcription, "language", "en")
    monkeypatch.setattr(
        transcription,
        "AudioSegment",
        types.SimpleNamespace(from_wav=lambda p: object()),
    )
    monkeypatch.setattr(
        transcription, "extract_audio_features", lambda *a, **k: _fake_audio_features()
    )

    segments = [
        _FakeSegment(
            i * 5.0, (i + 1) * 5.0, "and then we go on" + ("." if i in {7, 14} else "")
        )
        for i in range(20)
    ]

    class _Model:
        def transcribe(self, audio_path, **kwargs):
            return iter(segments), object()

    clips = transcription.transcribe_with_features(
        _Model(), "audio.wav", "cpu", min_duration=30, max_duration=60
    )

    assert _durations(clips) == [40, 35, 25]
    assert any(d > 30 for d in _durations(clips))  # not pinned to the floor
    assert clips[0]["start"] == 0.0
    assert clips[-1]["end"] == 100.0
    assert clips[0]["text"].endswith("go on.")


def test_build_faster_whisper_model_plain(monkeypatch):
    """Without batching, the raw WhisperModel is returned unwrapped."""
    sentinel = object()
    monkeypatch.setattr(transcription, "batched", False)
    monkeypatch.setattr(transcription, "WhisperModel", lambda *a, **k: sentinel)

    wrapped = {}
    monkeypatch.setattr(
        transcription,
        "BatchedInferencePipeline",
        lambda model: wrapped.setdefault("model", model),
    )

    result = transcription.build_faster_whisper_model("cpu")

    assert result is sentinel
    assert "model" not in wrapped


def test_transcribe_passes_batch_size_when_batched(monkeypatch):
    monkeypatch.setattr(transcription, "transcription_engine", "faster-whisper")
    monkeypatch.setattr(transcription, "batched", True)
    monkeypatch.setattr(transcription, "batch_size", 16)
    monkeypatch.setattr(transcription, "language", "en")
    monkeypatch.setattr(
        transcription,
        "AudioSegment",
        types.SimpleNamespace(from_wav=lambda p: object()),
    )
    monkeypatch.setattr(
        transcription, "extract_audio_features", lambda *a, **k: _fake_audio_features()
    )

    model = _FakeModel()
    transcription.transcribe_with_features(model, "audio.wav", "cuda", min_duration=999)

    assert len(model.calls) == 1
    assert model.calls[0].get("batch_size") == 16
