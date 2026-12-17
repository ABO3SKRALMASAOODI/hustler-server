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
