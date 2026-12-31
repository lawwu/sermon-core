from sermon_core.transcribe import hms, yield_ok


def test_hms_formats_whisper_style():
    assert hms(0) == "00:00:00.000"
    assert hms(71.25) == "00:01:11.250"
    assert hms(3723.5) == "01:02:03.500"


def test_hms_rounds_milliseconds():
    assert hms(1.0004) == "00:00:01.000"
    assert hms(1.9996) == "00:00:02.000"


def test_yield_ok_accepts_healthy_density():
    # ~15 bytes/sec is a normal sermon
    assert yield_ok("word " * 900, 300)


def test_yield_ok_rejects_hallucination_loop_density():
    # the "Thank you." failure produced ~1.5 bytes/sec
    assert not yield_ok("Thank you. " * 40, 300)


def test_yield_ok_zero_duration_requires_text():
    assert yield_ok("something", 0)
    assert not yield_ok("   ", 0)


# --- MLX cache handling: tests run without mlx or parakeet-mlx installed ---

import copy
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from sermon_core import transcribe as t


def _fake_mlx(monkeypatch, top_level=True):
    """Install a stand-in mlx.core that records memory calls."""
    calls = []
    record = lambda name: lambda *args: calls.append((name, *args))
    core: Any = types.ModuleType("mlx.core")
    core.metal = types.SimpleNamespace(
        clear_cache=record("metal.clear_cache"),
        set_cache_limit=record("metal.set_cache_limit"),
    )
    if top_level:
        core.clear_cache = record("clear_cache")
        core.set_cache_limit = record("set_cache_limit")
    pkg: Any = types.ModuleType("mlx")
    pkg.core = core
    monkeypatch.setitem(sys.modules, "mlx", pkg)
    monkeypatch.setitem(sys.modules, "mlx.core", core)
    return calls


class _Token:
    def __init__(self, text, start, duration=0.4, confidence=0.99):
        self.text, self.start, self.duration, self.confidence = text, start, duration, confidence
        self.end = start + duration


def _speak(text, start, confidence=0.99, step=0.5):
    """One token per word, half a second apart."""
    return [_Token(f" {w}", start + i * step, confidence=confidence) for i, w in enumerate(text.split())]


def _result(*token_lists):
    return types.SimpleNamespace(
        sentences=[
            types.SimpleNamespace(
                start=ts[0].start, end=ts[-1].end, text="".join(x.text for x in ts), tokens=ts
            )
            for ts in token_lists
        ]
    )


def _write_wav(path, seconds):
    import wave

    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(100)  # tiny file; the fake model never reads it
        out.writeframes(b"\0\0" * int(seconds * 100))
    return path


class _FakeModel:
    def __init__(self, fail=False):
        self.fail = fail

    def transcribe(self, path, chunk_duration, overlap_duration):
        if self.fail:
            raise RuntimeError("decode failed")
        return _result([_Token(" In", 0.0), _Token(" the", 0.5), _Token(" beginning ", 1.0, 1.5)])


@pytest.fixture(autouse=True)
def _short_audio(tmp_path, monkeypatch):
    """a.wav and b.wav in the working directory, too short to hold a hole."""
    monkeypatch.chdir(tmp_path)
    for name in ("a.wav", "b.wav"):
        _write_wav(tmp_path / name, 3)


def test_cache_is_emptied_after_every_file(monkeypatch):
    calls = _fake_mlx(monkeypatch)
    monkeypatch.setattr(t, "_MODEL", _FakeModel())
    text = t.transcribe_parakeet(Path("a.wav"))
    t.transcribe_parakeet(Path("b.wav"))
    assert text == "[00:00:00.000 --> 00:00:02.500]   In the beginning\n"
    assert calls == [("clear_cache",), ("clear_cache",)]


def test_cache_is_emptied_when_transcription_fails(monkeypatch):
    calls = _fake_mlx(monkeypatch)
    monkeypatch.setattr(t, "_MODEL", _FakeModel(fail=True))
    with pytest.raises(RuntimeError):
        t.transcribe_parakeet(Path("a.wav"))
    assert calls == [("clear_cache",)]


def test_model_load_caps_the_cache_once(monkeypatch):
    calls = _fake_mlx(monkeypatch)
    loads = []
    parakeet: Any = types.ModuleType("parakeet_mlx")
    parakeet.from_pretrained = lambda name: loads.append(name) or _FakeModel()
    monkeypatch.setitem(sys.modules, "parakeet_mlx", parakeet)
    monkeypatch.setattr(t, "_MODEL", None)
    t._parakeet()
    t._parakeet()
    assert loads == ["mlx-community/parakeet-tdt-0.6b-v3"]
    assert calls == [("set_cache_limit", t.MLX_CACHE_LIMIT_BYTES)]


def test_older_mlx_uses_the_metal_namespace(monkeypatch):
    calls = _fake_mlx(monkeypatch, top_level=False)
    monkeypatch.setattr(t, "_MODEL", _FakeModel())
    t.transcribe_parakeet(Path("a.wav"))
    assert calls == [("metal.clear_cache",)]


def test_audio_is_transcribed_in_short_chunks(monkeypatch):
    # Parakeet skips sentences on long chunks (300 s lost 9% of one sermon's words).
    _fake_mlx(monkeypatch)
    seen = {}

    class Model(_FakeModel):
        def transcribe(self, path, chunk_duration, overlap_duration):
            seen.update(chunk=chunk_duration, overlap=overlap_duration)
            return super().transcribe(path, chunk_duration, overlap_duration)

    monkeypatch.setattr(t, "_MODEL", Model())
    t.transcribe_parakeet(Path("a.wav"))
    assert seen["chunk"] <= 30
    assert 0 < seen["overlap"] < seen["chunk"]


# --- Listening again to holes ---


class _HoleModel:
    """First call returns the whole file with a hole; later calls return `again`."""

    def __init__(self, first, again):
        self.first, self.again, self.clips = first, again, []

    def transcribe(self, path, chunk_duration, overlap_duration):
        import wave

        if Path(path).name != "hole.wav":
            return _result(*self.first)
        with wave.open(str(path)) as clip:
            self.clips.append(clip.getnframes() / clip.getframerate())
        return _result(*copy.deepcopy(self.again))


BEFORE = "He told them this parable."  # 0.0 to 2.4 s
AFTER = "Then the crowd rejoiced."  # from 12.0 s


def _run(monkeypatch, tmp_path, again, seconds=14.0, first=None):
    """Transcribe audio with a hole from 2.4 to 12 s. `again` is timed from the start of the
    clip, which is also the start of the file: the hole begins less than 3 s in."""
    _fake_mlx(monkeypatch)
    alignment: Any = types.ModuleType("parakeet_mlx.alignment")

    def tokens_to_sentences(tokens):
        out = [[]]
        for token in tokens:
            out[-1].append(token)
            if token.text.endswith("."):
                out.append([])
        return _result(*filter(None, out)).sentences

    alignment.tokens_to_sentences = tokens_to_sentences
    monkeypatch.setitem(sys.modules, "parakeet_mlx", types.ModuleType("parakeet_mlx"))
    monkeypatch.setitem(sys.modules, "parakeet_mlx.alignment", alignment)
    model = _HoleModel(first or [_speak(BEFORE, 0.0), _speak(AFTER, 12.0)], again)
    monkeypatch.setattr(t, "_MODEL", model)
    text = t.transcribe_parakeet(_write_wav(tmp_path / "sermon.wav", seconds))
    return [line.split("]   ")[1] for line in text.splitlines()], text, model


def test_a_dropped_sentence_is_heard_again(monkeypatch, tmp_path):
    lines, text, model = _run(monkeypatch, tmp_path, [_speak("All his opponents were humiliated.", 5.0)])
    assert lines == [BEFORE, "All his opponents were humiliated.", AFTER]
    assert "[00:00:05.000 --> 00:00:07.400]   All his" in text
    assert model.clips == [14.0]  # 3 s either side, cut off at the ends of the audio


def test_recovered_words_are_timed_from_the_start_of_the_file(monkeypatch, tmp_path):
    first = [_speak(BEFORE, 20.0), _speak(AFTER, 32.0)]
    first.insert(0, [_Token(" So.", 0.0, 19.9)])
    # The clip starts at 22.4 - 3 = 19.4 s, so 5.6 s into it is 25 s.
    _, text, model = _run(
        monkeypatch, tmp_path, [_speak("All his opponents were humiliated.", 5.6)], 34.0, first
    )
    assert "[00:00:25.000 --> 00:00:27.400]   All his" in text
    assert model.clips == [pytest.approx(14.6)]  # ends with the audio, 34 s


def test_unsure_words_are_left_out(monkeypatch, tmp_path):
    # Sung lyrics come back garbled, and the model is less sure of them.
    lines, _, _ = _run(monkeypatch, tmp_path, [_speak("Holy garden of the light.", 5.0, 0.86)])
    assert lines == [BEFORE, AFTER]


def test_each_recovered_sentence_is_judged_on_its_own(monkeypatch, tmp_path):
    again = [_speak("Holy garden light.", 3.0, 0.86), _speak("Please be seated now.", 6.0)]
    lines, _, _ = _run(monkeypatch, tmp_path, again)
    assert lines == [BEFORE, "Please be seated now.", AFTER]


def test_a_short_sentence_needs_a_longer_one_beside_it(monkeypatch, tmp_path):
    assert _run(monkeypatch, tmp_path, [_speak("Right.", 5.0)])[0] == [BEFORE, AFTER]
    again = [_speak("Right.", 5.0), _speak("Turn to chapter nine.", 6.0)]
    assert _run(monkeypatch, tmp_path, again)[0] == [BEFORE, "Right.", "Turn to chapter nine.", AFTER]


def test_words_already_in_the_transcript_are_not_repeated(monkeypatch, tmp_path):
    # The second listen can place the neighbouring words just inside the hole.
    again = [_speak("this parable.", 2.5), _speak("All his opponents were humiliated.", 5.0),
             _speak("Then the", 10.9)]
    assert _run(monkeypatch, tmp_path, again)[0] == [BEFORE, "All his opponents were humiliated.", AFTER]


def test_a_word_cut_by_the_edge_of_the_hole_is_left_out(monkeypatch, tmp_path):
    again = [[_Token(" par", 2.0), _Token("able.", 2.5)], _speak("All his opponents were humiliated.", 5.0)]
    assert _run(monkeypatch, tmp_path, again)[0][1] == "All his opponents were humiliated."


def test_a_missing_opening_and_ending_are_heard_again(monkeypatch, tmp_path):
    first = [_speak(BEFORE, 6.0)]
    lines, _, model = _run(monkeypatch, tmp_path, [_speak("Good morning to you.", 1.0)], 20.0, first)
    assert lines == ["Good morning to you.", BEFORE]
    assert model.clips == [9.0, pytest.approx(14.6)]


def test_audio_without_holes_is_heard_once(monkeypatch, tmp_path):
    lines, _, model = _run(
        monkeypatch, tmp_path, [], 5.0, [_speak(BEFORE, 0.0), _speak("Then the crowd.", 3.0)]
    )
    assert lines == [BEFORE, "Then the crowd."]
    assert model.clips == []


def test_nothing_heard_at_all_stays_empty(monkeypatch, tmp_path):
    assert _run(monkeypatch, tmp_path, [], first=[[_Token("", 0.0, 0.0)]])[1] == ""
