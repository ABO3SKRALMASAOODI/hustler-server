"""#555: a hosted transcript that guessed the wrong language is redone by the
hosted engine with the language named, not by hours of local whisper."""
from pathlib import Path
import sys
import wave

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import transcribe
from schemas import Word


def _wav(tmp_path, seconds=600):
    path = tmp_path / "long.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(np.zeros(seconds * 16000, dtype="<i2").tobytes())
    return str(path)


def _words(n):
    return [Word(w=f"w{i}", t0=i * 2.0, t1=i * 2.0 + 1) for i in range(n)]


def _setup(monkeypatch, hosted):
    calls = []
    monkeypatch.setattr(transcribe.config, "TRANSCRIBER", "deepgram")
    monkeypatch.setattr(transcribe.config, "DEEPGRAM_MODEL", "nova-3")

    def deepgram(path, language=None, model=None):
        calls.append((language, model))
        return hosted(language, model)

    monkeypatch.setattr(transcribe, "_transcribe_deepgram", deepgram)
    monkeypatch.setattr(transcribe, "_recover_missing_dialogue",
                        lambda path, words, lang, warnings: (words, lang))
    return calls


def test_wrong_language_guess_is_redone_with_the_language_named(tmp_path, monkeypatch):
    def hosted(language, model):
        if language is None:
            return _words(2), "id"                  # the bad guess
        if model == "nova-3":
            raise ValueError("deepgram 400: language not supported")
        return _words(250), language
    calls = _setup(monkeypatch, hosted)
    monkeypatch.setattr(transcribe, "_detect_spoken_language", lambda p: "ja")
    whisper = []
    monkeypatch.setattr(transcribe, "_transcribe_whisper",
                        lambda *a, **k: whisper.append(1) or (_words(10), "ja"))
    warnings = []
    words, lang = transcribe.transcribe(_wav(tmp_path), warnings)
    assert lang == "ja" and len(words) == 250
    assert calls == [(None, None), ("ja", "nova-3"), ("ja", "nova-2")]
    assert not whisper                              # no hours on the CPU
    assert any("language named" in w for w in warnings)


def test_local_whisper_still_runs_when_the_named_language_stays_thin(tmp_path, monkeypatch):
    calls = _setup(monkeypatch, lambda language, model: (_words(2), "id"))
    monkeypatch.setattr(transcribe, "_detect_spoken_language", lambda p: "hu")
    monkeypatch.setattr(transcribe, "_transcribe_whisper",
                        lambda *a, **k: (_words(300), "hu"))
    words, lang = transcribe.transcribe(_wav(tmp_path), [])
    assert lang == "hu" and len(words) == 300
    assert ("hu", "nova-2") in calls


def test_no_language_found_goes_straight_to_local_whisper(tmp_path, monkeypatch):
    calls = _setup(monkeypatch, lambda language, model: (_words(1), "tr"))
    monkeypatch.setattr(transcribe, "_detect_spoken_language", lambda p: None)
    monkeypatch.setattr(transcribe, "_transcribe_whisper",
                        lambda *a, **k: (_words(120), "ar"))
    words, lang = transcribe.transcribe(_wav(tmp_path), [])
    assert lang == "ar" and calls == [(None, None)]


def test_named_language_replaces_detect_language_in_the_request(monkeypatch, tmp_path):
    sent = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"results": {"channels": [{"alternatives": [{"words": []}]}]}}

    def post(url, params=None, **kw):
        sent.update(params)
        return _Resp()

    monkeypatch.setattr(transcribe.requests, "post", post)
    monkeypatch.setattr(transcribe, "_upload_payload", lambda p: (b"", "audio/wav"))
    transcribe._transcribe_deepgram("x.wav", language="ja", model="nova-2")
    assert sent["language"] == "ja" and sent["model"] == "nova-2"
    assert "detect_language" not in sent


def _spoken(monkeypatch, voiced_s):
    """The wav's gaps hold this many voiced seconds, whatever its samples."""
    def gaps(wav, words):
        heard = sum(w.t1 - w.t0 for w in words)
        left = max(0.0, voiced_s - 2 * heard)
        if left:
            yield np.zeros(int(left * 16000), dtype="float32"), 0.0, 0.0, 600.0
    monkeypatch.setattr(transcribe, "_voiced_gaps", gaps)


def test_a_wrong_guess_just_over_the_sparse_limit_is_redone_too(tmp_path, monkeypatch):
    """Job 146685: Romanian guessed 'it', 60 words in 1004 s (limit: 50)."""
    calls = _setup(monkeypatch, lambda language, model: (
        (_words(280), language) if language else (_words(40), "it")))
    _spoken(monkeypatch, 560)
    monkeypatch.setattr(transcribe, "_detect_spoken_language", lambda p: "ro")
    warnings = []
    words, lang = transcribe.transcribe(_wav(tmp_path), warnings)
    assert lang == "ro" and len(words) == 280
    assert calls == [(None, None), ("ro", "nova-3")]
    assert any("language named" in w for w in warnings)


def test_a_transcript_that_heard_the_speech_is_not_asked_again(tmp_path, monkeypatch):
    calls = _setup(monkeypatch, lambda language, model: (_words(250), "en"))
    _spoken(monkeypatch, 560)
    monkeypatch.setattr(transcribe, "_detect_spoken_language",
                        lambda p: (_ for _ in ()).throw(AssertionError("not needed")))
    words, lang = transcribe.transcribe(_wav(tmp_path), [])
    assert lang == "en" and len(words) == 250 and calls == [(None, None)]


def test_a_second_ask_that_still_misses_the_speech_changes_nothing(tmp_path, monkeypatch):
    _setup(monkeypatch, lambda language, model: (
        (_words(60), language) if language else (_words(40), "it")))
    _spoken(monkeypatch, 560)
    monkeypatch.setattr(transcribe, "_detect_spoken_language", lambda p: "ro")
    words, lang = transcribe.transcribe(_wav(tmp_path), [])
    assert lang == "it" and len(words) == 40


def test_a_clip_nobody_speaks_in_never_loads_the_local_model(tmp_path, monkeypatch):
    """Project 6939: 54 clips of music and effects, up to 75 s of whisper each."""
    calls = _setup(monkeypatch, lambda language, model: ([], "en"))

    def loaded(*a, **k):
        raise AssertionError("the local model has nothing to decode")
    for name in ("get_model", "_detect_spoken_language", "_transcribe_whisper"):
        monkeypatch.setattr(transcribe, name, loaded)
    warnings = []
    assert transcribe.transcribe(_wav(tmp_path, 45), warnings) == ([], "en")
    assert calls == [(None, None)] and not warnings


def test_noise_and_a_tone_hold_no_voice_for_the_real_detector(tmp_path):
    t = np.arange(45 * 16000) / 16000
    sound = 3000 * np.sin(2 * np.pi * 220 * t) + \
        np.random.default_rng(1).normal(0, 800, len(t))
    path = tmp_path / "fx.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(sound.astype("<i2").tobytes())
    assert transcribe._no_voice(str(path)) is True


def test_speech_the_hosted_engine_missed_still_reaches_the_local_model(tmp_path, monkeypatch):
    """Arabic heard as nothing (projects 295/296): there is a voice in it."""
    _setup(monkeypatch, lambda language, model: ([], "pt"))
    monkeypatch.setattr(transcribe, "_no_voice", lambda p: False)
    monkeypatch.setattr(transcribe, "_detect_spoken_language", lambda p: "ar")
    monkeypatch.setattr(transcribe, "_transcribe_whisper",
                        lambda *a, **k: (_words(120), "ar"))
    words, lang = transcribe.transcribe(_wav(tmp_path), [])
    assert lang == "ar" and len(words) == 120


def test_voice_that_could_not_be_measured_is_not_called_silence(tmp_path):
    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"not audio")
    assert transcribe._no_voice(str(bad)) is False


def test_the_detector_is_asked_exactly_as_whisper_asks_it(tmp_path, monkeypatch):
    """Four clips of project 6939 hold a voice under 250 ms, and whisper heard
    words in them: no minimum length may stand between the two."""
    import faster_whisper.vad as vad
    path = tmp_path / "blip.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(np.ones(130 * 16000, dtype="<i2").tobytes())
    asked = []

    def detector(samples, sampling_rate, **settings):
        asked.append((len(samples) / sampling_rate, settings))
        return [{"start": 0, "end": 3200}] if len(asked) == 3 else []
    monkeypatch.setattr(vad, "get_speech_timestamps", detector)
    assert transcribe._no_voice(str(path)) is False
    assert [round(n) for n, _ in asked] == [60, 61, 11]

    sent = {}

    class _Model:
        def transcribe(self, wav, **kwargs):
            sent.update(kwargs)
            return [], None
    monkeypatch.setattr(transcribe, "get_model", lambda: _Model())
    transcribe._transcribe_whisper(str(path))
    assert sent["vad_parameters"] == asked[0][1]


def _guess(name, sure):
    lang = transcribe.HostedLanguage(name)
    lang.confidence = sure
    return lang


def _relative(monkeypatch, tmp_path, sure, heard, named=966):
    """p6948: ten minutes of Catalan came back as 935 half-Spanish words."""
    asked = []
    calls = _setup(monkeypatch, lambda language, model: (
        (_words(935), _guess("es", sure)) if language is None
        else (_words(named), language)))
    monkeypatch.setattr(transcribe, "_mostly_unheard", lambda *a: False)
    monkeypatch.setattr(transcribe, "_detect_spoken_language",
                        lambda p: asked.append(1) or heard)
    words, lang = transcribe.transcribe(_wav(tmp_path), [])
    return len(words), str(lang), calls, asked


def test_a_close_relative_the_engine_was_unsure_of_is_named(tmp_path, monkeypatch):
    n, lang, calls, _ = _relative(monkeypatch, tmp_path, 0.9418, "ca")
    assert (n, lang) == (966, "ca") and calls[1] == ("ca", "nova-3")


def test_a_sure_guess_costs_no_second_look(tmp_path, monkeypatch):
    n, lang, calls, asked = _relative(monkeypatch, tmp_path, 0.9999, "ca")
    assert (n, lang) == (935, "es") and len(calls) == 1 and not asked


def test_an_unsure_guess_that_was_right_stands(tmp_path, monkeypatch):
    n, lang, calls, _ = _relative(monkeypatch, tmp_path, 0.79, "es")
    assert (n, lang) == (935, "es") and len(calls) == 1


def test_a_named_reading_that_loses_speech_is_not_kept(tmp_path, monkeypatch):
    n, lang, _calls, _ = _relative(monkeypatch, tmp_path, 0.9, "ca", named=500)
    assert (n, lang) == (935, "es")


def test_the_hosted_answer_carries_how_sure_it_was():
    _words_, lang = transcribe._parse_deepgram({"results": {"channels": [{
        "detected_language": "es", "language_confidence": 0.94,
        "alternatives": [{"words": []}]}]}})
    assert lang == "es" and lang.confidence == 0.94


def test_a_portuguese_um_is_a_word_and_an_english_one_a_hesitation(tmp_path, monkeypatch):
    """#3185: "quando um deles" lost its "um" in the captions."""
    def said(lang):
        words = [Word(w=w, t0=i * 2.0, t1=i * 2.0 + 1, filler=w in ("um,", "uh"))
                 for i, w in enumerate(["quando", "um,", "uh", "deles"] * 40)]
        _setup(monkeypatch, lambda language, model: (words, lang))
        got, _ = transcribe.transcribe(_wav(tmp_path, 60), [])
        return [w.w for w in got[:4] if w.filler]
    assert said("pt-BR") == ["uh"] and said("de") == ["uh"]
    assert said("en") == ["um,", "uh"]
