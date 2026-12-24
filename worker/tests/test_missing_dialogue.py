from pathlib import Path
import sys
import wave

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import transcribe
from schemas import Word


@pytest.fixture(autouse=True)
def hosted_gaps_unanswered(monkeypatch):
    # These tests are about the local pass; no test asks the real service.
    def refused(audio, language):
        raise ValueError("no hosted engine in this test")
    monkeypatch.setattr(transcribe, "_deepgram_gap", refused)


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

    def recognize(source, *, presegmented=False, language=None):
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



def test_many_short_gaps_decode_in_packed_windows(tmp_path, monkeypatch):
    """#555: a long source's gaps held thousands of short voiced spans and each
    one was a whole whisper window on the box CPU, so a 2.3-hour upload's index
    ran for hours. Spans are packed into windows; each word lands at its span."""
    from faster_whisper import vad
    rate = 16000
    path = tmp_path / "long.wav"
    seconds = 600
    audio = np.zeros(seconds * rate, dtype="<i2")
    lines = [3 + 4 * k for k in range(140)]        # a 1 s line every 4 s
    for s in lines:
        audio[s * rate:(s + 1) * rate] = 16000
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(audio.tobytes())
    known = [Word(w="Start", t0=0, t1=1), Word(w="End", t0=seconds - 1, t1=seconds)]
    monkeypatch.setattr(transcribe.config, "TRANSCRIBER", "deepgram")
    monkeypatch.setattr(transcribe, "_transcribe_deepgram", lambda _: (known, "en"))

    def activity(samples, **kwargs):
        voiced = np.flatnonzero(samples)
        if not len(voiced):
            return []
        cuts = np.flatnonzero(np.diff(voiced) > 1)
        starts = [voiced[0], *voiced[cuts + 1]]
        ends = [*voiced[cuts], voiced[-1]]
        return [{"start": int(a), "end": int(b) + 1} for a, b in zip(starts, ends)]

    monkeypatch.setattr(vad, "get_speech_timestamps", activity)
    calls = []

    def recognize(samples, **kwargs):
        calls.append(len(samples) / rate)
        voiced = np.flatnonzero(samples)
        cuts = np.flatnonzero(np.diff(voiced) > 1)
        starts = [voiced[0], *voiced[cuts + 1]]
        ends = [*voiced[cuts], voiced[-1]]
        # distinct words: 140 copies of one token are a decoder loop
        # (transcript_noise), not the recovered dialogue this test packs
        return [Word(w=f"line{len(calls)}x{k}", t0=a / rate, t1=(b + 1) / rate)
                for k, (a, b) in enumerate(zip(starts, ends))], "en"

    monkeypatch.setattr(transcribe, "_transcribe_whisper", recognize)
    words, _ = transcribe.transcribe(str(path))
    found = sorted(round(w.t0) for w in words if w.w.startswith("line"))
    assert found == lines
    assert all(abs((w.t1 - w.t0) - 1) < 0.01 for w in words
               if w.w.startswith("line"))
    # 140 one-second spans: one call each before, a handful of windows now.
    assert len(calls) <= 10
    assert max(calls) <= transcribe.RECOVERY_WINDOW_S + 1


def _long_gappy(tmp_path, monkeypatch, lines, seconds):
    from faster_whisper import vad
    rate = 16000
    path = tmp_path / "gaps.wav"
    audio = np.zeros(seconds * rate, dtype="<i2")
    for s in lines:
        audio[s * rate:(s + 20) * rate] = 16000
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(audio.tobytes())

    def activity(samples, **kwargs):
        voiced = np.flatnonzero(samples)
        if not len(voiced):
            return []
        cuts = np.flatnonzero(np.diff(voiced) > 1)
        return [{"start": int(a), "end": int(b) + 1} for a, b in
                zip([voiced[0], *voiced[cuts + 1]], [*voiced[cuts], voiced[-1]])]
    monkeypatch.setattr(vad, "get_speech_timestamps", activity)
    known = [Word(w="Start", t0=0, t1=1, speaker=0),
             Word(w="End", t0=seconds - 1, t1=seconds, speaker=0)]
    monkeypatch.setattr(transcribe.config, "TRANSCRIBER", "deepgram")
    monkeypatch.setattr(transcribe, "_transcribe_deepgram", lambda _: (known, "en-US"))
    # The hosted transcript was accepted as it is; only its gaps are at stake.
    monkeypatch.setattr(transcribe, "_mostly_unheard", lambda *a: False)
    monkeypatch.setattr(transcribe, "_too_sparse", lambda *a: False)
    return str(path)


def test_gaps_are_decoded_by_the_hosted_engine_not_on_the_cpu(tmp_path, monkeypatch):
    """Job 146817: 88 gap windows of a 3-hour upload took 8,332 s of local
    whisper while the customer waited."""
    lines = list(range(5, 1505, 25))                    # sixty 20 s passages
    path = _long_gappy(tmp_path, monkeypatch, lines, 1520)
    asked = []

    def heard(audio, language):
        import io
        with wave.open(io.BytesIO(audio)) as w:
            assert w.getparams()[:3] == (1, 2, 16000)
            asked.append((w.getnframes() / 16000, language))
        return [Word(w=f"line{len(asked)}", t0=2.0, t1=3.0)]
    monkeypatch.setattr(transcribe, "_deepgram_gap", heard)
    monkeypatch.setattr(transcribe, "_transcribe_whisper",
                        lambda *a, **k: pytest.fail("decoded on the CPU"))
    words, lang = transcribe.transcribe(path)
    found = [w for w in words if w.w.startswith("line")]
    assert sorted(w.t0 for w in found) == sorted({w.t0 for w in found})
    assert len(found) == len(asked) >= 60 and lang == "en-US"
    assert all(any(s <= w.t0 < s + 20 for s in lines) for w in found)
    assert all(size <= transcribe.RECOVERY_WINDOW_S for size, _ in asked)


def test_only_a_window_the_hosted_engine_missed_is_decoded_locally(tmp_path, monkeypatch):
    path = _long_gappy(tmp_path, monkeypatch, [5, 30, 55], 80)
    calls = []

    def heard(audio, language):
        calls.append(1)
        if len(calls) == 2:
            raise ValueError("deepgram 503")
        return []                                       # heard nothing: final
    monkeypatch.setattr(transcribe, "HOSTED_GAP_CALLS", 1)
    monkeypatch.setattr(transcribe, "_deepgram_gap", heard)
    local = []
    monkeypatch.setattr(transcribe, "_transcribe_whisper", lambda a, **k: (
        local.append(k.get("language")) or [Word(w="Recovered", t0=1, t1=2)], "en"))
    words, _ = transcribe.transcribe(path)
    assert local == ["en-US"] and len(calls) == 3
    assert [w.w for w in words] == ["Start", "Recovered", "End"]


def _answer(*words):
    return {"results": {"channels": [{"alternatives": [{"words": [
        {"word": w, "start": i, "end": i + 0.5, "confidence": c}
        for i, (w, c) in enumerate(words)]}]}]}}


def test_a_gap_is_read_in_any_language_and_in_the_transcripts(monkeypatch):
    """p6777: English passages of a Spanish film; p6062: the named reading
    heard more. The one with more words the engine is sure of stands."""
    monkeypatch.undo()
    monkeypatch.setattr(transcribe.config, "DEEPGRAM_MODEL", "nova-3")
    said, asked = {}, []

    def ask(params, audio, kind, retries=None):
        asked.append((params["model"], params["language"]))
        got = said[params["language"]]
        if isinstance(got, Exception):
            raise got
        return got
    monkeypatch.setattr(transcribe, "_ask_deepgram", ask)
    heard = lambda: [w.w for w in transcribe._deepgram_gap(b"RIFF", "es-419")]
    said.update(multi=_answer(("the", .9), ("great", .9), ("fire", .9)), es=_answer(("de", .3), ("grey", .2), ("faia", .2), ("si", .3)))
    assert heard() == ["the", "great", "fire"]
    assert asked == [("nova-3", "multi"), ("nova-3", "es")]
    said.update(multi=_answer(("ok", .9)), es=_answer(("hola", .9), ("tio", .8)))
    assert heard() == ["hola", "tio"]
    # a language the engine cannot name still has its other reading
    said.update(multi=_answer(("ok", .9)), es=ValueError("deepgram 400: language"))
    assert heard() == ["ok"]
    # an answer with no alternatives is nothing heard; no answer at all is not
    said.update(multi={"results": {"channels": [{}]}}, es=ValueError("deepgram 400"))
    assert heard() == []
    said.update(multi=ValueError("deepgram 503"))
    with pytest.raises(ValueError):
        heard()


def test_a_busy_service_is_waited_out_before_the_cpu_is_used(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.undo()
    slept, posts = [], []
    ok = {"results": {"channels": [{"alternatives": [{"words": [
        {"word": "hello", "start": 0.1, "end": 0.4}]}]}]}}

    def post(*a, **k):
        posts.append(1)
        return SimpleNamespace(status_code=429 if len(posts) < 5 else 200,
                               text="too many requests", json=lambda: ok)
    monkeypatch.setattr(transcribe.requests, "post", post)
    monkeypatch.setattr(transcribe.time, "sleep", slept.append)
    assert [w.w for w in transcribe._deepgram_gap(b"RIFF", "en")] == ["hello"]
    assert len(posts) == 6 and sum(slept) < 45
