from pathlib import Path
import sys
import wave

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import transcribe
from schemas import Word


def audio_with_missing_line(tmp_path):
    path = tmp_path / "speech.wav"
    audio = np.zeros(24 * 16000, dtype="<i2")
    audio[12 * 16000:14 * 16000] = 16000
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(audio.tobytes())
    return str(path)


def test_recover_voiced_gap_inside_an_accepted_hosted_index(tmp_path, monkeypatch):
    from faster_whisper import vad
    wav = audio_with_missing_line(tmp_path)
    known = [Word(w="First", t0=0, t1=1, speaker=2), Word(w="line", t0=1, t1=2), Word(w="Last", t0=20, t1=21, speaker=3)]
    assert not transcribe._too_sparse(known, 24)
    monkeypatch.setattr(transcribe.config, "TRANSCRIBER", "deepgram")
    monkeypatch.setattr(transcribe, "_transcribe_deepgram", lambda path: (known, "en"))

    def activity(samples, **kwargs):
        voiced = np.flatnonzero(samples)
        return [{"start": voiced[0], "end": voiced[-1]+1}] if len(voiced) else []

    monkeypatch.setattr(vad, "get_speech_timestamps", activity)
    calls = []

    def recognize(samples, **kwargs):
        calls.append(len(samples))
        i = int(np.flatnonzero(samples)[0])
        return [Word(w="Dialogue", t0=i / 16000, t1=i / 16000 + 1)], "en"

    monkeypatch.setattr(transcribe, "_transcribe_whisper", recognize)
    words, language = transcribe.transcribe(wav)
    assert [w.w for w in words] == ["First", "line", "Dialogue", "Last"]
    assert words[0] == known[0] and words[1] == known[1] and words[3] == known[2]
    assert (words[2].t0, words[2].t1, language) == (12, 13, "en")
    assert len(calls) == 1 and calls[0] < 4 * 16000


def test_secondary_failure_preserves_the_primary_words(tmp_path, monkeypatch):
    from faster_whisper import vad
    wav = audio_with_missing_line(tmp_path)
    primary = [Word(w="A", t0=0, t1=1), Word(w="a", t0=1, t1=2), Word(w="B", t0=20, t1=21)]
    monkeypatch.setattr(transcribe.config, "TRANSCRIBER", "deepgram")
    monkeypatch.setattr(transcribe, "_transcribe_deepgram", lambda _: (primary, "en"))
    monkeypatch.setattr(vad, "get_speech_timestamps", lambda x, **kw: [{"start": 0, "end": len(x)}])
    def unavailable(*args, **kwargs):
        raise RuntimeError("model unavailable")
    monkeypatch.setattr(transcribe, "_transcribe_whisper", unavailable)
    words, language = transcribe.transcribe(wav)
    assert words == primary and language == "en"


def test_local_transcriber_also_recovers_missing_speech(tmp_path, monkeypatch):
    from faster_whisper import vad
    wav = audio_with_missing_line(tmp_path)
    monkeypatch.setattr(transcribe.config, "TRANSCRIBER", "whisper")
    monkeypatch.setattr(vad, "get_speech_timestamps", lambda a, **kw: [{"start": 0, "end": len(a)}])
    known = Word(w="Original", t0=9, t1=10, speaker=0)

    def recognize(source, *, presegmented=False):
        if presegmented:
            return [Word(w="Recovered", t0=2, t1=3)], "en"
        return [known], "en"

    monkeypatch.setattr(transcribe, "_transcribe_whisper", recognize)
    words, _ = transcribe.transcribe(wav)
    assert words == [known, Word(w="Recovered", t0=12, t1=13)]


def test_a_word_stretched_over_dropped_speech_gives_the_hole_back_to_recovery(tmp_path, monkeypatch):
    """p6338: "ครับ" ran 18.6-30.06 s while the speaker went on; its caption held 11.5 s and the hole was never heard."""
    from faster_whisper import vad
    wav = audio_with_missing_line(tmp_path)                   # speech at 12-14 s
    primary = [Word(w="นะ", t0=1.5, t1=2.0), Word(w="ครับ", t0=2.0, t1=19.9, confidence=1.0), Word(w="ภาพ", t0=19.9, t1=20.3)]
    monkeypatch.setattr(transcribe.config, "TRANSCRIBER", "deepgram")
    monkeypatch.setattr(transcribe, "_transcribe_deepgram", lambda path: (primary, "th"))
    monkeypatch.setattr(vad, "get_speech_timestamps",
                        lambda s, **kw: [{"start": np.flatnonzero(s)[0], "end": np.flatnonzero(s)[-1] + 1}] if s.any() else [])

    def recognize(samples, **kwargs):
        i = int(np.flatnonzero(samples)[0])
        return [Word(w="ความ", t0=i / 16000, t1=i / 16000 + .5)], "th"

    monkeypatch.setattr(transcribe, "_transcribe_whisper", recognize)
    words, _ = transcribe.transcribe(wav)
    assert [w.w for w in words] == ["นะ", "ครับ", "ความ", "ภาพ"]
    assert words[1].t0 == 2.0 and words[1].t1 - words[1].t0 <= transcribe.WORD_MOST_S
    assert words[2].t0 == 12.0
