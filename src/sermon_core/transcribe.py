"""ASR engine: Parakeet TDT 0.6B v3 (MLX), whisper.cpp fallback.

Chosen from a head-to-head benchmark on sermon audio:
Parakeet was the fastest engine tested (~48x real-time including model load)
and the only one that produced zero hallucinations on silent/quiet audio —
the failure mode that silently destroyed 64 archive transcripts when
whisper's decoder locked onto a "Thank you." loop during pre-service
silence. whisper.cpp with `--max-context 0` is the configured fallback for
audio Parakeet yields too little text on.

Output is whisper-format `[HH:MM:SS.mmm --> HH:MM:SS.mmm]  text` lines so
every downstream consumer (parse.py, and older whisper-based archives)
keeps working unchanged.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import wave
from pathlib import Path

from .source import Source

# Short chunks: on long ones Parakeet silently skips whole sentences. On a
# 46-minute sermon, 300 s chunks left nine stretches of 8-56 s with no text
# (645 words); 120 s left seven, 60 s three, 30 s none.
# Checked on five more recordings: 30 s dropped no sermon text that 300 s had.
CHUNK_SECONDS = 30.0
OVERLAP_SECONDS = 10.0

# Even at 30 s Parakeet now and then skips a sentence, so every stretch with no
# words is heard again on its own, with a little audio either side. Most of
# those stretches are music, where a second listen returns garbled lyrics, so a
# recovered sentence is kept only if the model was sure of it.
HOLE_SECONDS = 2.0
HOLE_PAD_SECONDS = 3.0
HOLE_MIN_CONFIDENCE = 0.96  # mean over a sentence's tokens
HOLE_MIN_WORDS = 3  # one or two stray words are usually noise

MIN_BYTES_PER_SEC = 5.0  # healthy sermons yield ~15-35 bytes/sec of audio

# MLX keeps freed GPU buffers in a cache for reuse and, by default, lets that
# cache grow very large without giving it back: a ~400-sermon backfill ended
# up holding 49 GB on a 64 GB Mac, deep into swap. Measured on a 13-minute
# file (Apple silicon, 64 GB): uncapped, one file left 11.7 GB cached and four
# files 14.3 GB; a 2 GB cap ran at the same speed; a 0 GB cap at half speed.
# So: cap the cache at 2 GB, and empty it after every file.
MLX_CACHE_LIMIT_BYTES = 2 * 1024**3

_MODEL = None


def hms(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def yield_ok(text: str, duration_seconds: float) -> bool:
    """Reject suspiciously sparse output (silent-failure guard)."""
    if duration_seconds <= 0:
        return bool(text.strip())
    return len(text.encode()) / duration_seconds >= MIN_BYTES_PER_SEC


def _mlx_memory_fn(name: str):
    """Current mlx has these at mx.*; older releases only under mx.metal.*."""
    import mlx.core as mx

    return getattr(mx, name, None) or getattr(mx.metal, name)


def _parakeet():
    global _MODEL
    if _MODEL is None:
        from parakeet_mlx import from_pretrained

        _mlx_memory_fn("set_cache_limit")(MLX_CACHE_LIMIT_BYTES)
        _MODEL = from_pretrained("mlx-community/parakeet-tdt-0.6b-v3")
    return _MODEL


def _holes(tokens: list, duration: float) -> list[tuple[float, float]]:
    """Stretches of HOLE_SECONDS or more with no words, including both ends of the audio."""
    holes, end = [], 0.0
    for start, token_end in [(t.start, t.end) for t in tokens] + [(duration, duration)]:
        if start - end >= HOLE_SECONDS:
            holes.append((end, start))
        end = max(end, token_end)
    return holes


def _words(tokens: list) -> list[list]:
    """Group tokens into words; a token that opens a word starts with a space."""
    words: list[list] = []
    for token in tokens:
        if token.text.startswith(" ") or not words:
            words.append([])
        words[-1].append(token)
    return words


def _spelling(word: list) -> str:
    return re.sub(r"[^\w']", "", "".join(t.text for t in word)).lower()


def _trim_repeats(words: list[list], before: list[list], after: list[list]) -> list[list]:
    """Drop words at either edge that the transcript already has next to the hole."""
    spell = lambda ws: [_spelling(w) for w in ws]  # noqa: E731
    for n in range(min(5, len(words), len(before)), 0, -1):
        if spell(words[:n]) == spell(before[-n:]):
            words = words[n:]
            break
    for n in range(min(5, len(words), len(after)), 0, -1):
        if spell(words[-n:]) == spell(after[:n]):
            words = words[:-n]
            break
    return words


def _confident(words: list[list]) -> list[list]:
    """Keep the sentences the model was sure of. A sentence shorter than
    HOLE_MIN_WORDS is kept only beside a longer one that was."""
    sentences: list[list[list]] = [[]]
    for word in words:
        sentences[-1].append(word)
        if word[-1].text.rstrip().endswith((".", "?", "!")):
            sentences.append([])
    kept = []
    for sentence in filter(None, sentences):
        scores = [t.confidence for word in sentence for t in word]
        sure = sum(scores) / len(scores) >= HOLE_MIN_CONFIDENCE
        spoken = sum(bool(_spelling(word)) for word in sentence)
        kept.append((sentence, sure and spoken > 0, spoken >= HOLE_MIN_WORDS))
    out = []
    for i, (sentence, sure, long_enough) in enumerate(kept):
        beside = any(s and n for _, s, n in kept[max(0, i - 1) : i + 2])
        if sure and (long_enough or beside):
            out += sentence
    return out


def _listen(model, audio: wave.Wave_read, start: float, end: float) -> list:
    """Tokens heard in [start, end] of the audio, timed from the start of the file."""
    rate = audio.getframerate()
    first = round(start * rate)
    audio.setpos(first)
    frames = audio.readframes(round(end * rate) - first)
    with tempfile.TemporaryDirectory() as tmp:
        clip = Path(tmp) / "hole.wav"
        with wave.open(str(clip), "wb") as out:
            out.setparams(audio.getparams())
            out.writeframes(frames)
        result = model.transcribe(
            str(clip), chunk_duration=CHUNK_SECONDS, overlap_duration=OVERLAP_SECONDS
        )
    tokens = [t for sentence in result.sentences for t in sentence.tokens]
    for token in tokens:
        token.start += first / rate
        token.end = token.start + token.duration
    return tokens


def _fill_holes(model, wav: Path, tokens: list) -> list:
    """Listen again to each hole and return the tokens with recovered speech put in."""
    with wave.open(str(wav), "rb") as audio:
        duration = audio.getnframes() / audio.getframerate()
        filled = []
        for start, end in _holes(tokens, duration):
            heard = _listen(
                model, audio, max(0.0, start - HOLE_PAD_SECONDS), min(duration, end + HOLE_PAD_SECONDS)
            )
            # Token times wobble by about one 80 ms step between listens.
            words = [w for w in _words(heard) if start - 0.1 <= w[0].start < end - 0.1]
            words = _trim_repeats(
                words,
                before=_words([t for t in tokens if start - 10 <= t.start < start]),
                after=_words([t for t in tokens if end <= t.start < end + 10]),
            )
            for token in (t for word in _confident(words) for t in word):
                token.start = max(token.start, start)
                filled.append(token)
    return sorted(tokens + filled, key=lambda t: t.start) if filled else tokens


def _sentences(tokens: list) -> list:
    from parakeet_mlx.alignment import tokens_to_sentences

    return tokens_to_sentences(tokens)


def transcribe_parakeet(wav: Path) -> str:
    model = _parakeet()
    try:
        result = model.transcribe(
            str(wav), chunk_duration=CHUNK_SECONDS, overlap_duration=OVERLAP_SECONDS
        )
        tokens = [t for sentence in result.sentences for t in sentence.tokens]
        filled = _fill_holes(model, wav, tokens)
    finally:
        _mlx_memory_fn("clear_cache")()
    lines = [
        f"[{hms(s.start)} --> {hms(s.end)}]   {s.text.strip()}"
        for s in (result.sentences if filled is tokens else _sentences(filled))
        if s.text.strip()
    ]
    return "\n".join(lines) + "\n" if lines else ""


def transcribe_whisper_cpp(wav: Path, config: Source) -> str:
    """Fallback engine; requires whisper_bin/whisper_model in the church config."""
    if not (config.whisper_bin and config.whisper_model):
        return ""
    # Machine-local and optional: a checkout without it falls back to low_yield, not a crash.
    if not (Path(config.whisper_bin).exists() and Path(config.whisper_model).exists()):
        return ""
    proc = subprocess.run(
        [str(config.whisper_bin), "-m", str(config.whisper_model),
         "-t", "7", "-mc", "0", "-f", str(wav)],
        capture_output=True, text=True, timeout=3600,
    )
    return proc.stdout if proc.returncode == 0 else ""


def transcribe(wav: Path, duration_seconds: float, config: Source) -> tuple[str, str]:
    """Transcribe with validation; returns (text, engine_used). Empty text = failure."""
    text = transcribe_parakeet(wav)
    if yield_ok(text, duration_seconds):
        return text, "parakeet_v3"
    fallback = transcribe_whisper_cpp(wav, config)
    if yield_ok(fallback, duration_seconds):
        return fallback, "wcpp_mc0"
    # Neither passed: keep the longer output but flag it as low yield
    best = text if len(text) >= len(fallback) else fallback
    return (best, "low_yield") if best.strip() else ("", "failed")
